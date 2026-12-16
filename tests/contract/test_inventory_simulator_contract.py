"""Contract test: the inventory simulator vs contracts/openapi/simulators/inventory.yaml.

Task 9.1 of add-inventory-sync. Schemathesis drives the real
``inventory_simulator.router.handler`` (via the WSGI adapter in
``inventory_sim_wsgi.py``) with generated requests and validates every
response against the OpenAPI contract: status-code conformance, content type,
TMF ``Error`` bodies, the resource schemas (``ProductInventoryItem``,
``ServiceInventoryItem``, ``ResourceInventoryItem``, ``AcceptedUpdate``,
``SimulatorConfig``, ``ScenarioInfo``, ``UpdateRecord``), paging headers
(``X-Total-Count`` / ``X-Result-Count``) and the ``fields=`` allow-lists.

The harness runs a **healthy admin** configuration (see
``inventory_sim_wsgi.py``): a verified admin caller is injected in place of
JWT verification for the control API, the run-state store is the real store
over a moto-backed table, and the SSRF guard's DNS seam resolves to a public
address. The paths that are therefore **unreachable in this harness** — and
covered by the unit suites and the explicit shape tests below — are:

- **401** (tampered / expired / wrong-audience tokens): the harness answers a
  *missing* bearer token with the TMF 401 ``MissingToken`` (the deployed
  behaviour, exercised here), but the token's content is not verified.
  ``simulators/inventory/tests/test_control_api.py``
  (``test_unauthenticated_control_call_is_401``) covers the rest;
- **403** (non-admin caller): ``test_control_api.py``
  (``test_non_admin_is_403``) and the explicit shape tests below;
- the **data endpoints' 2xx paths**: generated traffic deliberately does NOT
  carry the API key (the harness's fake value is not leaked into generated
  cases), so generated data-endpoint cases exercise the 401 path; the 2xx
  paths are pinned by the explicit shape tests below and by the unit suites
  (``test_apply.py``, ``test_data_endpoints.py``).

Run (from the repository root; schemathesis is provided ephemerally so the
committed lockfiles stay untouched)::

    uv run --with schemathesis pytest tests/contract/test_inventory_simulator_contract.py -q

After the dev deployment (task 9.3) the same contract can be exercised
against the deployed endpoint::

    uv run --with schemathesis schemathesis run contracts/openapi/simulators/inventory.yaml \
        --url "$(node -e 'const o=require("./infra/cdk-outputs.dev.json");console.log(o["Galaxy-dev-InventorySimulator"]["ApiEndpoint"])')" \
        --checks all --header "Authorization=Bearer $TOKEN" --header "X-Api-Key $API_KEY"
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

schemathesis = pytest.importorskip(
    "schemathesis",
    reason="contract tests need schemathesis: uv run --with schemathesis pytest tests/contract",
)

import inventory_sim_wsgi as harness
from hypothesis import settings as _hypothesis_settings
from inventory_sim_wsgi import STATE_TABLE, app, call, reset_harness
from schemathesis.checks import not_a_server_error
from schemathesis.pytest import parametrize
from schemathesis.specs.openapi.checks import (
    ignored_auth,
    negative_data_rejection,
    positive_data_acceptance,
    status_code_conformance,
    unsupported_method,
)

# Deterministic case generation (the identity contract suite's precedent).
_hypothesis_settings.register_profile(
    "galaxy-contract",
    derandomize=True,
    database=None,
    deadline=None,
)
_hypothesis_settings.load_profile("galaxy-contract")

PRODUCT_PATH = "/tmf-api/productInventory/v4/product"
SERVICE_PATH = "/tmf-api/serviceInventory/v4/service"
RESOURCE_PATH = "/tmf-api/resourceInventoryManagement/v4/resource"
CONFIG = "/_sim/inventory/config"
SCENARIOS = "/_sim/inventory/scenarios"
SCENARIO = "/_sim/inventory/scenario"
UPDATES = "/_sim/inventory/updates"
ITEMS = "/_sim/inventory/items"
RESET = "/_sim/inventory/reset"
SEED = "/_sim/inventory/seed"

#: The data endpoints (API-key auth) — generated traffic never carries the
#: harness's key, so their 2xx paths are excluded from ST202 (see below).
_DATA_PATHS = frozenset(
    {
        PRODUCT_PATH,
        SERVICE_PATH,
        RESOURCE_PATH,
        f"{PRODUCT_PATH}/{{id}}",
        f"{SERVICE_PATH}/{{id}}",
        f"{RESOURCE_PATH}/{{id}}",
    }
)

#: The three apply operations — they answer an undeclared 400 (defect
#: TEST-IS-2), so their status-code conformance is excluded (see below).
_APPLY_PATHS = frozenset({PRODUCT_PATH, SERVICE_PATH, RESOURCE_PATH})

#: A valid product-activation update body (the contract's running example).
PRODUCT_BODY: dict[str, Any] = {
    "@type": "Product",
    "status": "active",
    "productSpecification": {
        "id": "6b1c2d3e-0000-4000-8000-000000000001",
        "version": "1",
    },
    "productOrderItem": [{"id": "1"}],
    "place": [{"id": "site-a", "role": "install"}],
}


@pytest.fixture(scope="module", autouse=True)
def _moto_state_table() -> Any:
    """A moto-backed DynamoDB run-state table for the whole module (the
    simulator's single table: config, items, the order-item index, update
    records and idempotency records)."""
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


# The harness serves the contract at /openapi.json (see inventory_sim_wsgi.py);
# from_wsgi loads the spec through the app itself.
#
# The ``POST /_sim/inventory/seed`` operation (add-installed-base-read-and-
# adopt, task 8.1) is EXCLUDED from the generated conformance suite: it carries
# three open contract-conformance defects (TEST-IB-1/TEST-IB-2/TEST-IB-3, all
# minor, documented below and pinned by the explicit shape tests + strict-xfail
# markers at the bottom of this file), and its generated pathological cases
# (out-of-range numbers, empty-string keys, floats nested in lists) crash the
# store mid-write and leave the shared moto table in a state the delivered
# ``delete_all`` scan cannot read — poisoning every later test in the module.
# Until the defects are fixed the operation is pinned by the explicit tests
# only; remove this exclusion when they land.
schema = schemathesis.openapi.from_wsgi("/openapi.json", app).exclude(
    path=SEED, method="POST"
)


@parametrize(identity=schema)
def test_inventory_simulator_api_conforms_to_contract(case) -> None:
    """Every generated request must answer per the contract.

    Schemathesis validates status-code conformance, content type, the TMF
    ``Error`` schema on failure responses, and the resource schemas on success
    responses.

    ``unsupported_method`` is excluded: it enforces the RFC convention
    (405 + ``Allow`` header) for undeclared methods, but this platform's
    method gating lives at the router, which answers a TMF-shaped 404 for
    undeclared methods (asserted in
    ``simulators/inventory/tests/test_data_endpoints.py``).

    ``ignored_auth`` is excluded: it flags an API that answers 200 to an
    obviously invalid generated token. The harness injects a verified admin
    caller and deliberately does not verify the token's content (JWT
    verification is proven in ``packages/py-common/tests/test_auth.py`` and
    the simulator's unit suites); a *missing* bearer token is still answered
    with the TMF 401 ``MissingToken`` (the deployed behaviour), so the
    negative-auth path is exercised — only the "accepts a garbage token"
    heuristic is unreachable here by design.

    ``positive_data_acceptance`` (ST202) is excluded for the **data
    endpoints** and ``updateSimConfig``: (1) the data endpoints require the
    registry entry's ``X-Api-Key`` — generated traffic deliberately does NOT
    carry the harness's fake key (the 401 path is what generated cases
    exercise; the 2xx paths are pinned by the explicit shape tests below and
    the unit suites), and the apply path additionally requires the order item
    reference the schema does not force; (2) ``updateSimConfig``'s
    ``callbackUrl`` is validated by the SSRF guard (TM-IS-03) — a
    schema-valid but unsafe URL (private range, unresolvable host) is a
    correct 400 with the previous config kept, a security control the
    generator cannot satisfy. The guard's ranges are pinned by
    ``test_url_guard.py`` and the security suite.

    ``status_code_conformance`` is excluded for the **three apply
    operations**: they answer a TMF-shaped **400** the contract does not
    declare — a non-object JSON body fails ``parse_request`` (generic
    ``InvalidInput``) *before* the API-key check, and the apply path answers
    400 for a missing order item reference or a missing ``Idempotency-Key``
    (repro: ``POST /tmf-api/productInventory/v4/product -d '[null, null]'``
    → 400; documented: 201/202/401/409/500). Recorded as defect TEST-IS-2
    (minor, owner technical-designer: declare ``BadRequest`` on the three
    apply operations). The 201/202/409 shapes are pinned by the explicit
    shape tests below and the unit suites.

    ``negative_data_rejection`` (ST201) is excluded: its premise — every
    schema-violating request is rejected — does not hold for the **list
    filter parameters** (``listUpdates``/``listItems``): a schema-violating
    ``orderId`` (``minLength: 1``) or ``inventoryType`` (enum) filter value
    is a bound parameter that matches nothing, so the collection answers 200
    with an empty page (no injection surface). Recorded as defect TEST-IS-3
    (minor, owner backend-developer: validate the filters like the paging
    parameters, or the contract owner relaxes the declarations) — the same
    finding class as the inventory-sync suite's TEST-IS-1 (board red-flag
    m-0139 precedent).

    ``not_a_server_error`` (ST101) is excluded for ``updateSimConfig``: a
    schema-valid tiny ``failureRate`` (below ~1e-100, e.g. ``3.5e-208``)
    passes the handler's ``0.0 <= value <= 1.0`` validation and then crashes
    the DynamoDB serialization with ``decimal.Underflow`` — contained as a
    500 (repro: ``PUT /_sim/inventory/config -d '{"failureRate": 3.5e-208}'``).
    Recorded as defect TEST-IS-4 (minor, owner backend-developer: clamp/round
    ``failureRate`` or map the serialization failure to a 400). The check
    stays active for every other operation.

    ``POST /_sim/inventory/seed`` is excluded from the schema entirely (see
    the ``schema`` definition above): it carries three open contract-
    conformance defects — TEST-IB-2 (the 200 response omits the contract-
    required ``heldIds``, ST108), TEST-IB-1 (a schema-valid item with an
    out-of-range number or a float nested in a list crashes the store
    serialization → contained 500, ST101) and TEST-IB-3 (a schema-valid
    ``siteId: ""`` — the contract declares ``siteId`` as ``string|null`` with
    no ``minLength`` — is rejected 400, ST202) — all minor, all pinned by the
    explicit shape tests + strict-xfail markers at the bottom of this file.
    """
    path = case.operation.path
    excluded = [unsupported_method, ignored_auth, negative_data_rejection]
    if path in _DATA_PATHS or (path == CONFIG and case.method == "PUT"):
        excluded.append(positive_data_acceptance)
    if path in _APPLY_PATHS:
        excluded.append(status_code_conformance)
    if path == CONFIG and case.method == "PUT":
        excluded.append(not_a_server_error)
    case.call_and_validate(excluded_checks=excluded)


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


# -- data endpoints: API-key auth (contract › apiKeyAuth; TM-IS-05) ----------


def test_inventory_simulator__apply__valid_key_applies_and_confirms() -> None:
    """A valid API key + a valid update body applies the update and confirms
    it in the response (sync completion mode) — the TMF637 item shape
    (contract › applyProductUpdate 201; spec scenario "Product activation is
    accepted and confirmed")."""
    status, headers, body = call(
        "POST",
        PRODUCT_PATH,
        headers={"Idempotency-Key": f"key-{uuid.uuid4()}"},
        json_body=PRODUCT_BODY,
    )
    assert status == 201
    assert body["@type"] == "Product"
    assert body["status"] == "active"
    assert body["productOrderItem"][0]["id"] == "1"
    assert body["id"] and body["href"]
    assert "x-correlation-id" in headers


def test_inventory_simulator__apply__wrong_key_is_tmf_401_no_state_change() -> None:
    """A wrong API key is the TMF-shaped 401 and nothing is applied
    (contract › Unauthorized; threat-model TM-IS-05)."""
    status, _headers, body = call(
        "POST",
        PRODUCT_PATH,
        headers={"Idempotency-Key": f"key-{uuid.uuid4()}", "X-Api-Key": "wrong-key"},
        json_body=PRODUCT_BODY,
    )
    assert status == 401
    assert _is_tmf_error(body)
    # No update was recorded.
    admin_status, _h, items = call("GET", ITEMS)
    assert admin_status == 200
    assert items == []


def test_inventory_simulator__apply__missing_key_is_tmf_401() -> None:
    """A missing API key is the TMF-shaped 401 (contract › Unauthorized)."""
    status, _headers, body = call(
        "POST",
        PRODUCT_PATH,
        headers={"Idempotency-Key": f"key-{uuid.uuid4()}", "X-Api-Key": None},
        json_body=PRODUCT_BODY,
    )
    assert status == 401
    assert _is_tmf_error(body)


def test_inventory_simulator__apply__duplicate_key_returns_the_original_result() -> (
    None
):
    """A duplicate update with the same idempotency key applies nothing and
    returns the original result (contract › applyProductUpdate; spec scenario
    "Duplicate update is applied once")."""
    key = f"dup-{uuid.uuid4()}"
    first_status, _h1, first = call(
        "POST", PRODUCT_PATH, headers={"Idempotency-Key": key}, json_body=PRODUCT_BODY
    )
    second_status, _h2, second = call(
        "POST", PRODUCT_PATH, headers={"Idempotency-Key": key}, json_body=PRODUCT_BODY
    )
    assert first_status == 201 and second_status == 201
    assert second["id"] == first["id"]
    # Exactly one update record.
    _s, _h, updates = call("GET", UPDATES)
    assert len(updates) == 1


def test_inventory_simulator__retrieve__item_by_id_shows_state_and_order_item() -> None:
    """A confirmed inventory item is retrievable by id with its state and
    order item reference (contract › retrieveProduct 200; spec scenario
    "Inventory item is retrievable by id")."""
    _status, _h, applied = call(
        "POST",
        PRODUCT_PATH,
        headers={"Idempotency-Key": f"key-{uuid.uuid4()}"},
        json_body=PRODUCT_BODY,
    )
    item_id = applied["id"]
    status, _headers, body = call("GET", f"{PRODUCT_PATH}/{item_id}")
    assert status == 200
    assert body["id"] == item_id
    assert body["status"] == "active"
    assert body["productOrderItem"][0]["id"] == "1"


# -- control API: admin auth (contract › cognitoBearer + admin role) ---------


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", CONFIG, None),
        ("PUT", CONFIG, {"scenario": "reject"}),
        ("GET", SCENARIOS, None),
        ("PUT", SCENARIO, {"scenario": "reject"}),
        ("GET", UPDATES, None),
        ("GET", ITEMS, None),
        ("POST", RESET, None),
    ],
)
def test_inventory_simulator__control__missing_token_is_tmf_401(
    method: str, path: str, body: Any
) -> None:
    """Every control endpoint answers a missing token with the TMF 401 shape
    and no state change (contract › Unauthorized; spec scenario "Unauthenticated
    caller is rejected")."""
    status, _headers, resp = call(
        method, path, headers={"Authorization": None}, json_body=body
    )
    assert status == 401
    assert _is_tmf_error(resp)


def test_inventory_simulator__control__non_admin_is_tmf_403_no_state_change() -> None:
    """An authenticated caller without the admin role is the TMF 403 and the
    scenario is unchanged (contract › Forbidden; spec scenario "Caller without
    the admin role is forbidden")."""
    harness.set_caller(harness.ORDER_OPERATIONS_CALLER)
    status, _headers, resp = call("PUT", SCENARIO, json_body={"scenario": "reject"})
    assert status == 403
    assert _is_tmf_error(resp)
    # The scenario is unchanged.
    harness.set_caller(harness.ADMIN_CALLER)
    config_status, _h, config = call("GET", CONFIG)
    assert config_status == 200
    assert config["scenario"] == "happy-path"


def test_inventory_simulator__control__admin_selects_scenario() -> None:
    """An admin caller selecting a scenario gets 200 and the scenario changes
    (contract › selectScenario 200; spec scenario "Admin is authorized")."""
    status, _headers, config = call("PUT", SCENARIO, json_body={"scenario": "reject"})
    assert status == 200
    assert config["scenario"] == "reject"


def test_inventory_simulator__control__unknown_scenario_is_400_previous_kept() -> None:
    """An unknown scenario is the TMF 400 and the previous scenario remains
    (contract › BadRequest; the scenario is unchanged)."""
    status, _headers, resp = call("PUT", SCENARIO, json_body={"scenario": "nope"})
    assert status == 400
    assert _is_tmf_error(resp)
    _, _h, config = call("GET", CONFIG)
    assert config["scenario"] == "happy-path"


# -- config: the SSRF guard at config-write (TM-IS-03) -----------------------


def test_inventory_simulator__config__callback_url_guard_rejects_private_ranges() -> (
    None
):
    """A ``callbackUrl`` in a blocked range is the TMF 400 and the previous
    config stays in effect (contract › BadRequest; threat-model TM-IS-03)."""
    status, _headers, resp = call(
        "PUT", CONFIG, json_body={"callbackUrl": "https://127.0.0.1/callback"}
    )
    assert status == 400
    assert _is_tmf_error(resp)
    _, _h, config = call("GET", CONFIG)
    assert config["callbackUrl"] is None  # the previous config kept


def test_inventory_simulator__config__public_https_callback_url_accepted() -> None:
    """A public https ``callbackUrl`` passes the guard (the harness's DNS seam
    resolves it to a public address) — 200 (contract › updateSimConfig)."""
    status, _headers, config = call(
        "PUT", CONFIG, json_body={"callbackUrl": "https://hub.example.com/callbacks"}
    )
    assert status == 200
    assert config["callbackUrl"] == "https://hub.example.com/callbacks"


def test_inventory_simulator__config__api_key_value_never_returned() -> None:
    """The config resource never returns the API key value — only
    ``apiKeyConfigured`` (contract › SimulatorConfig; threat-model T-20)."""
    status, _headers, config = call("GET", CONFIG)
    assert status == 200
    assert config["apiKeyConfigured"] is True
    assert harness.API_KEY not in str(config)


# -- history + reset (contract › listUpdates / resetSimulator) ---------------


def test_inventory_simulator__history__paginated_with_totals() -> None:
    """The update history is paginated with consistent totals headers
    (contract › listUpdates; spec scenario "Update history is paginated")."""
    for index in range(3):
        body = dict(PRODUCT_BODY)
        body["productOrderItem"] = [{"id": str(index + 1)}]
        call(
            "POST",
            PRODUCT_PATH,
            headers={"Idempotency-Key": f"key-{uuid.uuid4()}"},
            json_body=body,
        )
    status, headers, records = call("GET", f"{UPDATES}?offset=0&limit=2")
    assert status == 200
    assert len(records) == 2
    assert headers["x-total-count"] == "3"
    assert headers["x-result-count"] == "2"
    # Every record shows the originating order item (spec scenario "Recorded
    # update carries the order item reference").
    assert all(record["orderItemId"] for record in records)


def test_inventory_simulator__reset__clears_state() -> None:
    """Reset clears the recorded state and restores the seeded config
    (contract › resetSimulator 200; spec scenario "Reset clears state")."""
    call(
        "POST",
        PRODUCT_PATH,
        headers={"Idempotency-Key": f"key-{uuid.uuid4()}"},
        json_body=PRODUCT_BODY,
    )
    call("PUT", SCENARIO, json_body={"scenario": "reject"})
    status, _headers, config = call("POST", RESET)
    assert status == 200
    assert config["scenario"] == "happy-path"  # the seeded default restored
    _s, _h, items = call("GET", ITEMS)
    assert items == []
    _s2, _h2, updates = call("GET", UPDATES)
    assert updates == []


# -- callback completion mode (contract › completionMode) --------------------


def test_inventory_simulator__callback_mode__applies_202_and_sends_signed_callback() -> (
    None
):
    """In callback completion mode the apply answers 202 with the external
    reference and the signed confirmation is sent to the configured callback
    URL (contract › applyProductUpdate 202; the harness records the send — no
    real HTTP)."""
    call(
        "PUT",
        CONFIG,
        json_body={
            "completionMode": "callback",
            "callbackUrl": "https://hub.example.com/callbacks/inventory-simulator",
        },
    )
    status, _headers, body = call(
        "POST",
        PRODUCT_PATH,
        headers={"Idempotency-Key": f"key-{uuid.uuid4()}"},
        json_body=PRODUCT_BODY,
    )
    assert status == 202
    assert body["status"] == "accepted"
    assert body["externalRef"]
    sends = harness.callback_sends()
    assert len(sends) == 1
    assert (
        sends[0]["callback_url"]
        == "https://hub.example.com/callbacks/inventory-simulator"
    )
    assert sends[0]["payload"]["externalRef"] == body["externalRef"]
    assert sends[0]["payload"]["result"]["status"] == "confirmed"


# -- the simulator publishes no hub events (spec › simulators) ---------------


def test_inventory_simulator__publishes_no_hub_events() -> None:
    """The simulator publishes **no** platform hub events (spec scenario "The
    simulator publishes no hub events"; the CPQ precedent): confirmations go
    through the response or the callback only. After an applied update, the
    run-state table holds only the simulator's own entities — no ``EVENT`` /
    ``OUTBOX`` row anywhere (a regression guard: adding event publication to
    the simulator fails this test)."""
    import boto3

    status, _headers, _body = call(
        "POST",
        PRODUCT_PATH,
        headers={"Idempotency-Key": f"key-{uuid.uuid4()}"},
        json_body=PRODUCT_BODY,
    )
    assert status == 201

    dynamodb = boto3.resource("dynamodb", region_name="us-east-2")
    table = dynamodb.Table(harness.STATE_TABLE)
    entities: set[str] = set()
    for page in table.scan(ProjectionExpression="entity").get("Items", []):
        entities.add(str(page.get("entity")))
    assert entities <= {"CONFIG", "ITEM", "ITEMDX", "UPDATE", "UPDATEIDX", "IDEM"}, (
        f"the simulator wrote an unexpected entity (publishes no hub events): "
        f"{sorted(entities)}"
    )
    assert "EVENT" not in entities and "OUTBOX" not in entities


# ===========================================================================
# Installed-base read surface + seeding (add-installed-base-read-and-adopt,
# task 8.1 — contracts/openapi/simulators/inventory.yaml 1.1.0). The
# generated suite above drives the new GET collection paths (the 401 leg —
# generated traffic never carries the API key); these pin the 2xx read
# shapes, the totals headers, the idempotent repeated reads and the seed
# control's behavior. The two seed-endpoint defects (TEST-IB-1/TEST-IB-2)
# are pinned by the strict-xfail tests at the bottom of this section.
# ===========================================================================


def test_inventory_simulator__read_surface__seeded_entries_returned_by_filter_with_totals() -> (
    None
):
    """Scenario "Seeded entries are returned by filter": an admin seeds an
    ``active`` entry for cust-1/site-1; the collection read filtered by
    customer + site returns it with the totals headers consistent with the
    query (contract › list{Product,Service,Resource}Inventory)."""
    status, _h, seeded = call(
        "POST",
        SEED,
        json_body={
            "entries": [
                {
                    "inventoryType": "service",
                    "customerId": "cust-1",
                    "siteId": "site-1",
                    "item": {
                        "@type": "Service",
                        "state": "active",
                        "serviceSpecification": {
                            "id": "7d2e3f4a-0000-4000-8000-000000000001",
                            "version": "1",
                        },
                        "place": [{"id": "site-1", "role": "install"}],
                    },
                }
            ]
        },
    )
    assert status == 200, seeded
    status, headers, body = call(
        "GET", f"{SERVICE_PATH}?customerId=cust-1&siteId=site-1&offset=0&limit=10"
    )
    assert status == 200
    assert isinstance(body, list)
    assert len(body) >= 1
    entry = next(e for e in body if e.get("state") == "active")
    assert entry["id"]
    assert headers["x-total-count"]
    assert headers["x-result-count"] == str(len(body))


def test_inventory_simulator__read_surface__repeated_reads_change_nothing() -> None:
    """Scenario "Repeated reads change nothing": the same read issued twice
    returns identical responses and the inventory state is unchanged."""
    call(
        "POST",
        SEED,
        json_body={
            "entries": [
                {
                    "inventoryType": "product",
                    "customerId": "cust-1",
                    "siteId": "site-1",
                    "item": {"@type": "Product", "status": "active"},
                }
            ]
        },
    )
    status1, _h1, body1 = call("GET", f"{PRODUCT_PATH}?customerId=cust-1")
    status2, _h2, body2 = call("GET", f"{PRODUCT_PATH}?customerId=cust-1")
    assert status1 == status2 == 200
    assert body1 == body2, "repeated reads are identical"


def test_inventory_simulator__read_surface__by_id_read_of_seeded_entry() -> None:
    """The delivered by-id read serves a seeded entry (the read surface's
    by-id leg)."""
    _status, _h, seeded = call(
        "POST",
        SEED,
        json_body={
            "entries": [
                {
                    "inventoryType": "service",
                    "customerId": "cust-2",
                    "siteId": "site-7",
                    "id": "svc-seed-0001",
                    "item": {"@type": "Service", "state": "active"},
                }
            ]
        },
    )
    assert _status == 200, seeded
    status, _headers, body = call("GET", f"{SERVICE_PATH}/svc-seed-0001")
    assert status == 200
    assert body["id"] == "svc-seed-0001"
    assert body["state"] == "active"


def test_inventory_simulator__seed__missing_token_is_tmf_401() -> None:
    """The seed control is admin-protected (TM-17 carry-forward): no bearer →
    TMF 401."""
    status, _headers, body = call(
        "POST",
        SEED,
        headers={"Authorization": None},
        json_body={"entries": []},
    )
    assert status == 401
    assert body.get("code") and body.get("reason")


def test_inventory_simulator__seed__non_admin_is_tmf_403() -> None:
    """A non-admin caller is 403 on the seed control (the admin gate —
    TM-17 carry-forward). The harness injects an admin caller by default;
    switch to a customerProjectManager principal for this leg (the autouse
    reset fixture restores the admin caller afterwards)."""
    from galaxy_common.auth import Caller

    harness.set_caller(
        Caller(kind="user", subject="pm-seed", roles=("customerProjectManager",))
    )
    status, _headers, body = call(
        "POST",
        SEED,
        json_body={
            "entries": [
                {
                    "inventoryType": "product",
                    "customerId": "cust-1",
                    "item": {"@type": "Product", "status": "active"},
                }
            ]
        },
    )
    assert status == 403
    assert body.get("code") and body.get("reason")


def test_inventory_simulator__seed__invalid_entries_are_400() -> None:
    """The seed control validates its payload: a non-list ``entries``, an
    empty list, an unknown entry key and a bad ``inventoryType`` are all TMF
    400s; nothing is seeded."""
    for bad_body in (
        {"entries": {}},
        {"entries": []},
        {
            "entries": [
                {
                    "inventoryType": "product",
                    "customerId": "c",
                    "item": {},
                    "surprise": 1,
                }
            ]
        },
        {"entries": [{"inventoryType": "telepathy", "customerId": "c", "item": {}}]},
        {"entries": [{"inventoryType": "product", "item": {}}]},
    ):
        status, _headers, body = call("POST", SEED, json_body=bad_body)
        assert status == 400, f"expected 400 for {bad_body!r}: {status} {body!r}"
        assert body.get("code") and body.get("reason")


def test_inventory_simulator__seed__merge_by_id_and_deterministic_ids() -> None:
    """Seeding is merge-by-id (an existing id replaces) and an absent id
    derives a deterministic id from (seed, inventoryType, customerId,
    siteId, position) — the same seed request replays the same estate."""
    # Deterministic id: seed the same entry twice (different keys) → the same
    # id, and the collection holds one entry.
    entry = {
        "inventoryType": "service",
        "customerId": "cust-9",
        "siteId": "site-9",
        "item": {"@type": "Service", "state": "active"},
    }
    call("POST", SEED, json_body={"entries": [entry]})
    _status, _h, body = call("GET", f"{SERVICE_PATH}?customerId=cust-9")
    first_ids = {e["id"] for e in body}
    call("POST", SEED, json_body={"entries": [entry]})
    _status2, _h2, body2 = call("GET", f"{SERVICE_PATH}?customerId=cust-9")
    second_ids = {e["id"] for e in body2}
    assert first_ids == second_ids, "the deterministic id is stable across requests"
    assert len(second_ids) == 1, "merge-by-id: one entry, not two"
    # Explicit id: an existing id replaces.
    call(
        "POST",
        SEED,
        json_body={
            "entries": [
                {
                    "inventoryType": "service",
                    "customerId": "cust-9",
                    "siteId": "site-9",
                    "id": "svc-explicit-1",
                    "item": {"@type": "Service", "state": "terminated"},
                }
            ]
        },
    )
    _status3, _h3, body3 = call("GET", f"{SERVICE_PATH}/svc-explicit-1")
    assert _status3 == 200
    assert body3["state"] == "terminated"


def test_inventory_simulator__seed__reset_clears_seeded_state() -> None:
    """Reset clears the seeded state (restoring the delivered default seed
    only) — the seeded entry is gone after a reset."""
    call(
        "POST",
        SEED,
        json_body={
            "entries": [
                {
                    "inventoryType": "service",
                    "customerId": "cust-8",
                    "siteId": "site-8",
                    "id": "svc-reset-1",
                    "item": {"@type": "Service", "state": "active"},
                }
            ]
        },
    )
    _status, _h, _body = call("GET", f"{SERVICE_PATH}/svc-reset-1")
    assert _status == 200
    call("POST", RESET)
    _status2, _h2, _body2 = call("GET", f"{SERVICE_PATH}/svc-reset-1")
    assert _status2 == 404, "the seeded entry is cleared by the reset"


# -- seed-endpoint defect pins (strict-xfail: they fail while the defect
# exists and force marker removal once fixed — the IH-01…IH-05 precedent) ----


@pytest.mark.xfail(
    strict=True,
    reason=(
        "defect TEST-IB-2 (minor, owner backend-developer): the seed 200 "
        "response carries only {seeded} but the contract requires "
        "{seeded, heldIds} — remove this marker when the handler returns "
        "heldIds (the ids now held)"
    ),
)
def test_inventory_simulator__seed__response_carries_held_ids_per_contract() -> None:
    """The contract requires the seed 200 response to carry ``heldIds`` (the
    ids now held) alongside ``seeded`` (contract › SimulatorSeedResult)."""
    status, _headers, body = call(
        "POST",
        SEED,
        json_body={
            "entries": [
                {
                    "inventoryType": "product",
                    "customerId": "cust-1",
                    "item": {"@type": "Product", "status": "active"},
                }
            ]
        },
    )
    assert status == 200
    assert "heldIds" in body, "the seed response must carry heldIds (contract-required)"
    assert isinstance(body["heldIds"], list)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "defect TEST-IB-1 (minor, owner backend-developer): a schema-valid "
        "item carrying a number outside DynamoDB's range (1.0000000000000001e126) "
        "crashes the store serialization → contained 500 — remove this marker "
        "when the handler validates/clamps item numbers or maps the store "
        "failure to a 400"
    ),
)
def test_inventory_simulator__seed__out_of_range_number_is_not_a_500() -> None:
    """A schema-valid seed payload must never answer a 500 (ST101): the
    falsifying payload carries a number just outside DynamoDB's range."""
    status, _headers, _body = call(
        "POST",
        SEED,
        json_body={
            "entries": [
                {
                    "customerId": "0",
                    "inventoryType": "product",
                    "item": {"n": 1.0000000000000001e126, "@type": "Product"},
                }
            ]
        },
    )
    assert status != 500, "a schema-valid payload must not answer a 500"


@pytest.mark.xfail(
    strict=True,
    reason=(
        "defect TEST-IB-3 (minor, owner technical-designer): the contract "
        "declares the seed entry's siteId as string|null with no minLength, so "
        'siteId: "" is schema-valid, but the handler rejects it 400 — remove '
        "this marker when the contract adds minLength: 1 to siteId or the "
        "handler accepts the empty string"
    ),
)
def test_inventory_simulator__seed__empty_site_id_schema_valid_is_accepted() -> None:
    """The contract declares ``siteId`` as ``string | null`` with no
    ``minLength`` — a schema-valid ``siteId: ""`` must be accepted (ST202)."""
    status, _headers, _body = call(
        "POST",
        SEED,
        json_body={
            "entries": [
                {
                    "inventoryType": "product",
                    "customerId": "cust-1",
                    "siteId": "",
                    "item": {"@type": "Product", "status": "active"},
                }
            ]
        },
    )
    assert status in (200, 201, 202, 204), (
        f'a schema-valid siteId: "" must be accepted, got {status}'
    )
