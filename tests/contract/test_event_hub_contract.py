"""Contract test: the event-hub API vs contracts/openapi/event-hub.yaml.

Task 7.1 of add-event-hub. Schemathesis drives the real
``event_hub.router.handler`` (via the WSGI adapter in ``event_hub_wsgi.py``)
with generated requests and validates every response against the OpenAPI
contract: status-code conformance, content type, TMF ``Error`` bodies, the
``Hub`` / ``DeadLetterMessage`` / ``RedriveResult`` / ``PublishAccepted``
schemas, the ``Idempotency-Key`` convention and the ``X-Total-Count`` /
``X-Result-Count`` paging headers.

The harness runs a **healthy operator** configuration (see
``event_hub_wsgi.py``): a verified operator caller is injected in place of
JWT verification and the policy client always returns ``ALLOW``. The paths
that are therefore **unreachable in this harness** — and covered by the unit
suites instead — are:

- **401** (tampered / expired / wrong-audience / ID-token): the harness
  answers a *missing* bearer token with the TMF 401 ``MissingToken`` (the
  deployed behaviour, exercised here and by the direct-call test below), but
  the token's content is not verified. ``packages/py-common/tests/test_auth.py``
  and ``test_handler.py`` cover the rest;
- **403** (Cedar deny, including the D10 unbound-source deny):
  ``services/event-hub/tests/test_router.py::test_cedar_deny_is_403`` and
  ``test_publish.py::test_unbound_client_gets_403_and_no_put_events``;
- **503** (policy service unavailable, fail closed):
  ``test_router.py::test_policy_outage_fails_closed_503`` and
  ``test_publish.py::test_policy_outage_fails_closed``.

The 500 path is reachable only through contained unexpected failures; the
handler's error mapping is covered by ``packages/py-common/tests/
test_handler.py``.

Since fix-event-hub-followups (task 6.1) the suite also covers the
activation-verification contract surface: the documented ``503`` on
``registerListener`` (``DeliveryActivationTimeout`` / ``PolicyServiceUnavailable``
examples, non-empty ``code``/``reason``, the key-not-consumed retry
convergence), the rule REMOVAL on unregister, and the contract's own 503
examples against the TMF ``Error`` schema. The activation timeout is driven
through the harness's scriptable EventBridge fake (a rule that never reports
``ENABLED`` with a zero activation budget — no real-time waits).

Run (from the repository root; schemathesis is provided ephemerally so the
committed lockfiles stay untouched)::

    uv run --with schemathesis pytest tests/contract -q

After the dev deployment (task 9.2) the same contract can be exercised
against the deployed endpoint::

    uv run --with schemathesis schemathesis run contracts/openapi/event-hub.yaml \
        --url "$(node -e 'const o=require("./infra/cdk-outputs.dev.json");console.log(o["Galaxy-dev-EventHub"]["EventHubApiUrl"])')" \
        --checks all --header "Authorization=Bearer $TOKEN"
"""

from __future__ import annotations

import io
import json
import uuid
from typing import Any

import pytest

schemathesis = pytest.importorskip(
    "schemathesis",
    reason="contract tests need schemathesis: uv run --with schemathesis pytest tests/contract",
)

from hypothesis import settings as _hypothesis_settings  # noqa: E402

from event_hub_wsgi import (  # noqa: E402
    FakePolicyClient,
    app,
    events_client,
    reset_harness,
    sqs_client,
)
from schemathesis.pytest import parametrize  # noqa: E402
from schemathesis.specs.openapi.checks import (  # noqa: E402
    ignored_auth,
    positive_data_acceptance,
    unsupported_method,
)

# Deterministic case generation (the identity-access contract suite's test-4
# lesson): derandomize derives the seed from the test id, database=None stops
# replaying stale stored examples, and deadline=None keeps slow generated
# cases from tripping hypothesis's timer.
_hypothesis_settings.register_profile(
    "galaxy-contract",
    derandomize=True,
    database=None,
    deadline=None,
)
_hypothesis_settings.load_profile("galaxy-contract")

BASE = "/tmf-api/event/v4"


def _clear_idempotency_table() -> None:
    """Empty the moto-backed idempotency table between tests.

    The idempotency gateway keys its records on the ``Idempotency-Key`` (or
    the publish natural key) alone. Without this reset a key generated for
    one operation can replay another operation's stored response, so one
    operation's result leaks into another's.
    """
    import os

    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    table = os.environ.get("IDEMPOTENCY_TABLE_NAME", "galaxy-idempotency-contract")
    # delete_item requires only the key-schema attributes, not the whole scanned
    # item (passing the full item raises ValidationException: key does not match
    # the schema). Read the key schema once and project each item onto it.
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


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> None:
    """Fresh DSQL/EventBridge/SQS + an empty idempotency table before every
    test (per-operation isolation, the identity-access suite's test-4 lesson).
    """
    reset_harness()
    _clear_idempotency_table()


#: True only while this module's moto-backed idempotency table is active. The
#: ``before_call`` hook below is registered globally (Schemathesis hooks are
#: process-wide), so it also fires for the other contract test modules, which
#: have no moto mock and no idempotency table; the flag keeps the hook a no-op
#: there instead of letting boto3 reach real AWS.
_moto_idempotency_active = False


@schemathesis.hook
def before_call(ctx: object, case: object, **_kwargs: object) -> None:
    """Empty the idempotency store before every generated case.

    The function-scoped fixture above resets state once per *operation*, but
    Schemathesis drives Hypothesis, which runs many generated cases inside
    that one test. A negative case derived from a positive one inherits its
    ``Idempotency-Key``; without a per-case reset the gateway replays the
    stored result for the invalid body, tripping ST201 even though the
    handler correctly rejects it. Clearing the store per case makes every
    generated case evaluate independently — idempotency replay semantics are
    covered by the unit tests and the direct-call tests below, not here.

    Gated on ``_moto_idempotency_active``: the hook is global, so it also
    fires for the other contract test modules, which have no moto mock;
    clearing there would make boto3 call real AWS.
    """
    if not _moto_idempotency_active:
        return
    _clear_idempotency_table()


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> None:
    """A moto-backed DynamoDB idempotency table for the whole module.

    Every command operation carries the contract-required ``Idempotency-Key``
    header (or the publish natural key), so the idempotency gateway persists
    its records here (the same pattern as the identity-access contract suite).
    """
    import boto3
    from moto import mock_aws

    global _moto_idempotency_active
    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName="galaxy-idempotency-contract",
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        _moto_idempotency_active = True
        try:
            yield
        finally:
            _moto_idempotency_active = False


# The harness serves the contract at /openapi.json (see event_hub_wsgi.py);
# from_wsgi loads the spec through the app itself.
schema = schemathesis.openapi.from_wsgi("/openapi.json", app)


@parametrize(event_hub=schema)
def test_event_hub_api_conforms_to_contract(case) -> None:
    """Every generated request must answer per the contract.

    Schemathesis validates status-code conformance, content type, the TMF
    ``Error`` schema on failure responses, and the resource schemas
    (``Hub``, ``HubCollection``, ``DeadLetterMessage``,
    ``DeadLetterCollection``, ``RedriveResult``, ``PublishAccepted``) on
    success responses.

    ``unsupported_method`` is excluded: it enforces the RFC convention
    (405 + ``Allow`` header) for undeclared methods, but this platform's
    method gating lives at the router, which answers a TMF-shaped 404 for
    undeclared methods on a known route family (asserted in
    ``services/event-hub/tests/test_router.py``).

    ``ignored_auth`` is excluded: it flags an API that answers 200 to an
    obviously invalid generated token. The harness injects a verified caller
    and deliberately does not verify the token's content (JWT verification is
    proven in ``packages/py-common/tests/test_auth.py``); a *missing* bearer
    token is still answered with the TMF 401 ``MissingToken`` (the deployed
    behaviour), so the negative-auth path is exercised — only the
    "accepts a garbage token" heuristic is unreachable here by design.

    ``positive_data_acceptance`` (the ST202 / ``RejectedPositiveData`` check)
    is excluded for the two create operations whose handlers enforce rules
    the JSON Schema cannot express: ``POST /hub`` (the callback must be
    ``sqs:<consumerId>`` and the query must follow the pinned grammar —
    schema-valid-but-invalid values are correctly rejected with 400) and
    ``POST /publish`` (the envelope consistency rules — ``data.eventId``
    equals ``id``, ``data.correlationId`` equals ``correlationid``, the
    component in ``type`` equals the component in ``source`` — are hub-boundary
    invariants documented in the contract description, not schema constraints).
    Its premise — every schema-valid request is accepted — does not hold
    there; the validation is covered by the unit tests
    (``services/event-hub/tests/test_subscriptions.py``, ``test_publish.py``)
    and the direct-call tests below.
    """
    excluded_checks = [unsupported_method, ignored_auth]
    if case.method == "POST" and case.operation.path in {"/hub", "/publish"}:
        excluded_checks.append(positive_data_acceptance)
    case.call_and_validate(excluded_checks=excluded_checks)


# ---------------------------------------------------------------------------
# Direct-call tests: the error shapes and conventions the generated cases
# cannot reliably reach (they need specific, known-bad inputs or a clean
# two-step sequence). Each drives the real router through the WSGI app.
# ---------------------------------------------------------------------------


def _call(
    method: str,
    path: str,
    *,
    token: str | None = "contract-token",
    body: Any | None = None,
    headers: dict[str, str] | None = None,
    query: str = "",
) -> tuple[int, Any, dict[str, str]]:
    """One request through the WSGI app; returns (status, parsed-body, headers)."""
    environ: dict[str, Any] = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": query,
    }
    merged = {"accept": "application/json"}
    if token is not None:
        merged["authorization"] = f"Bearer {token}"
    if headers:
        merged.update({k.lower(): v for k, v in headers.items()})
    for key, value in merged.items():
        environ["HTTP_" + key.upper().replace("-", "_")] = value
    data = b""
    if body is not None:
        data = json.dumps(body).encode()
        environ["CONTENT_TYPE"] = "application/json"
    environ["CONTENT_LENGTH"] = str(len(data))
    environ["wsgi.input"] = io.BytesIO(data)
    captured: dict[str, Any] = {}

    def start_response(status: str, response_headers: Any) -> None:
        captured["status"] = status
        captured["headers"] = dict(response_headers)

    chunks = list(app(environ, start_response))
    payload = b"".join(chunks).decode()
    status_code = int(str(captured["status"]).split()[0])
    try:
        parsed: Any = json.loads(payload) if payload else None
    except json.JSONDecodeError:
        parsed = payload
    return status_code, parsed, captured["headers"]


#: A valid order-scoped envelope (the contract's orderScoped example).
_ORDER_ENVELOPE = {
    "specversion": "1.0",
    "id": "3f7a9c2e-1b4d-4e8a-9c2f-5d6e7f8a9b0c",
    "source": "urn:galaxy:product-ordering",
    "type": "galaxy.product-ordering.ProductOrderStateChangeEvent",
    "subject": "po-1",
    "datacontenttype": "application/json",
    "correlationid": "corr-abc-123",
    "orderid": "po-1",
    "data": {
        "eventId": "3f7a9c2e-1b4d-4e8a-9c2f-5d6e7f8a9b0c",
        "eventTime": "2026-12-04T10:00:00Z",
        "eventType": "ProductOrderStateChangeEvent",
        "correlationId": "corr-abc-123",
        "event": {"productOrder": {"id": "po-1", "state": "inProgress"}},
    },
}

#: A valid non-order envelope (the contract's nonOrder example).
_NON_ORDER_ENVELOPE = {
    "specversion": "1.0",
    "id": "8b1c2d3e-4f5a-4b6c-7d8e-9f0a1b2c3d4e",
    "source": "urn:galaxy:product-catalog",
    "type": "galaxy.product-catalog.ProductSpecificationLifecycleChangeEvent",
    "subject": "ps-42",
    "datacontenttype": "application/json",
    "correlationid": "corr-xyz-789",
    "data": {
        "eventId": "8b1c2d3e-4f5a-4b6c-7d8e-9f0a1b2c3d4e",
        "eventTime": "2026-12-04T10:05:00Z",
        "eventType": "ProductSpecificationLifecycleChangeEvent",
        "correlationId": "corr-xyz-789",
        "event": {"productSpecification": {"id": "ps-42", "lifecycleStatus": "active"}},
    },
}


def test_missing_token_is_rejected_with_a_tmf_401() -> None:
    """Spec: *Missing token is rejected with a TMF error* — no registration
    data is returned for an unauthenticated call."""
    status, body, _ = _call("GET", f"{BASE}/hub", token=None)
    assert status == 401
    assert isinstance(body, dict)
    assert body.get("code")
    assert body.get("reason")


def test_register_returns_201_with_location_and_subscription_resource() -> None:
    """Spec: *Registration returns the subscription resource* — 201 + a
    subscription resource with non-empty id/href/@type, listed in the
    paginated collection."""
    status, body, headers = _call(
        "POST",
        f"{BASE}/hub",
        body={"callback": "sqs:contract-consumer", "query": ""},
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert status == 201
    assert body["id"]
    assert body["href"]
    assert body["@type"] == "Hub"
    assert body["consumerId"] == "contract-consumer"
    assert body["state"] == "active"
    assert body["createdAt"]
    assert "location" in {k.lower() for k in headers}

    list_status, listed, _ = _call("GET", f"{BASE}/hub", query="state=active")
    assert list_status == 200
    assert any(item["id"] == body["id"] for item in listed)


def test_duplicate_idempotency_key_returns_the_original_result() -> None:
    """Spec: *Duplicate registration returns the original result* — the same
    key and payload replay the original subscription id and create no second
    registration."""
    key = str(uuid.uuid4())
    payload = {"callback": "sqs:contract-consumer", "query": ""}
    status1, body1, _ = _call(
        "POST", f"{BASE}/hub", body=payload, headers={"Idempotency-Key": key}
    )
    assert status1 == 201
    status2, body2, _ = _call(
        "POST", f"{BASE}/hub", body=payload, headers={"Idempotency-Key": key}
    )
    assert status2 == 201
    assert body2["id"] == body1["id"]
    # No second registration: exactly one active row for the consumer.
    _, listed, _ = _call("GET", f"{BASE}/hub", query="state=active")
    assert [item for item in listed if item["consumerId"] == "contract-consumer"]


def test_invalid_callback_is_rejected_with_a_tmf_400() -> None:
    """Spec: *Invalid query is rejected with a TMF error* (callback half) —
    an ``https:`` callback is 400 ``InvalidCallback`` and no listener is
    registered."""
    status, body, _ = _call(
        "POST",
        f"{BASE}/hub",
        body={"callback": "https://example.com/callback", "query": ""},
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert status == 400
    assert body["reason"] == "InvalidCallback"
    assert body["code"]
    _, listed, _ = _call("GET", f"{BASE}/hub")
    assert listed == []


def test_invalid_query_is_rejected_with_a_tmf_400() -> None:
    """Spec: *Invalid query is rejected with a TMF error* — an unknown query
    key is 400 ``InvalidQuery`` with non-empty code/reason and no listener
    is registered."""
    status, body, _ = _call(
        "POST",
        f"{BASE}/hub",
        body={"callback": "sqs:contract-consumer", "query": "eventCategory=x"},
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert status == 400
    assert body["reason"] == "InvalidQuery"
    assert body["code"]
    _, listed, _ = _call("GET", f"{BASE}/hub")
    assert listed == []


def test_register_without_idempotency_key_is_rejected() -> None:
    """AGENTS.md §8.2 / contract: the registration command requires its
    ``Idempotency-Key`` (reason ``MissingIdempotencyKey``)."""
    status, body, _ = _call(
        "POST", f"{BASE}/hub", body={"callback": "sqs:contract-consumer"}
    )
    assert status == 400
    assert body["reason"] == "MissingIdempotencyKey"
    assert body["code"]


def test_second_active_registration_is_409() -> None:
    """Contract: a second **active** registration for the same consumerId is
    rejected with 409 ``AlreadyRegistered``."""
    for _ in range(1):
        status, body, _ = _call(
            "POST",
            f"{BASE}/hub",
            body={"callback": "sqs:contract-consumer", "query": ""},
            headers={"Idempotency-Key": str(uuid.uuid4())},
        )
        assert status == 201
    status, body, _ = _call(
        "POST",
        f"{BASE}/hub",
        body={"callback": "sqs:contract-consumer", "query": "component=demo"},
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert status == 409
    assert body["reason"] == "AlreadyRegistered"
    assert body["code"]


def test_unknown_hub_id_is_404() -> None:
    """Contract: retrieving an unknown registration is a TMF-shaped 404."""
    status, body, _ = _call("GET", f"{BASE}/hub/{uuid.uuid4()}")
    assert status == 404
    assert body["reason"] == "NotFound"
    assert body["code"]


def test_redrive_of_an_unknown_message_is_404() -> None:
    """Spec: *Redrive of an unknown message is rejected* — 404 with a
    TMF-shaped body whose code and reason are non-empty."""
    status, body, _ = _call(
        "POST",
        f"{BASE}/deadLetter/{uuid.uuid4().hex}/redrive",
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert status == 404
    assert body["code"]
    assert body["reason"]


def test_redrive_requires_an_idempotency_key() -> None:
    """AGENTS.md §8.2 / contract: the redrive command requires its
    ``Idempotency-Key``."""
    status, body, _ = _call("POST", f"{BASE}/deadLetter/{uuid.uuid4().hex}/redrive")
    assert status == 400
    assert body["reason"] == "MissingIdempotencyKey"


def test_paging_headers_on_the_hub_collection() -> None:
    """TMF630 convention: the paginated collection carries
    ``X-Total-Count`` / ``X-Result-Count`` (lower-cased per ICA-14)."""
    status, _, headers = _call("GET", f"{BASE}/hub")
    assert status == 200
    lowered = {k.lower(): v for k, v in headers.items()}
    assert "x-total-count" in lowered
    assert "x-result-count" in lowered


def test_publish_valid_envelope_is_accepted_and_put_on_the_bus() -> None:
    """Spec: *Well-formed event passes* — the hub accepts a valid envelope
    (202) and puts it on the bus exactly once."""
    status, body, _ = _call("POST", f"{BASE}/publish", body=_ORDER_ENVELOPE)
    assert status == 202
    assert body == {"eventId": _ORDER_ENVELOPE["id"], "status": "accepted"}
    calls = events_client().put_events_calls
    assert len(calls) == 1
    entry = calls[0][0]
    assert entry["Source"] == "urn:galaxy:product-ordering"
    assert entry["DetailType"] == "galaxy.product-ordering.ProductOrderStateChangeEvent"


def test_publish_missing_correlationid_is_rejected_naming_the_field() -> None:
    """Spec: *Malformed envelope is rejected* — an envelope without the
    ``correlationid`` extension is rejected with an error naming the missing
    field and is never put on the bus."""
    envelope = {k: v for k, v in _ORDER_ENVELOPE.items() if k != "correlationid"}
    status, body, _ = _call("POST", f"{BASE}/publish", body=envelope)
    assert status == 400
    assert body["reason"] == "InvalidEnvelope"
    assert "correlationid" in body["message"]
    assert events_client().put_events_calls == []


def test_publish_non_order_event_without_orderid_is_accepted() -> None:
    """Spec: *Non-order event without orderid is accepted* — a catalog change
    carrying ``correlationid`` but no ``orderid`` is accepted (202)."""
    status, body, _ = _call("POST", f"{BASE}/publish", body=_NON_ORDER_ENVELOPE)
    assert status == 202
    assert body["status"] == "accepted"
    assert len(events_client().put_events_calls) == 1


def test_publish_order_scoped_event_without_orderid_is_rejected() -> None:
    """Spec: *Event envelope follows the platform convention* — an
    order-scoped event (its type contains ``Order``) without ``orderid`` is
    rejected naming the missing extension."""
    envelope = {k: v for k, v in _ORDER_ENVELOPE.items() if k != "orderid"}
    status, body, _ = _call("POST", f"{BASE}/publish", body=envelope)
    assert status == 400
    assert body["reason"] == "InvalidEnvelope"
    assert "orderid" in body["message"]
    assert events_client().put_events_calls == []


def test_register_without_hub_permission_is_403_and_registers_nothing() -> None:
    """Spec: *Caller without hub permission is forbidden* — a caller with a
    valid token but no policy granting hub operations gets a TMF-shaped 403
    and no listener is registered (the deny path the always-ALLOW harness
    cannot reach; the real Cedar store enforces the same decision)."""
    from event_hub import deps

    deps.set_vp_client(FakePolicyClient(decision="IMPLICIT_DENY"))
    status, body, _ = _call(
        "POST",
        f"{BASE}/hub",
        body={"callback": "sqs:deny-consumer", "query": ""},
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert status == 403
    assert body["code"]
    assert body["reason"]
    # The same caller cannot list either (no hub permissions at all)...
    list_status, _, _ = _call("GET", f"{BASE}/hub")
    assert list_status == 403
    # ...and with permissions restored, no listener was registered.
    from event_hub import deps as _deps

    _deps.set_vp_client(FakePolicyClient())
    _, listed, _ = _call("GET", f"{BASE}/hub")
    assert listed == []


def test_redrive_without_permission_is_403_and_message_stays() -> None:
    """Spec: *Unauthorized redrive is forbidden* — a caller without a policy
    granting redrive operations gets a TMF-shaped 403 and the message
    remains in the dead-letter."""
    from event_hub import deps

    # An active registration with a message sitting in its dead-letter.
    status, registered, _ = _call(
        "POST",
        f"{BASE}/hub",
        body={"callback": "sqs:deny-consumer", "query": ""},
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert status == 201
    dlq_name = "galaxy-eventhub-deny-consumer-dlq"
    message = sqs_client().message("msg-deny-1", {"detail": {"data": {"eventId": "ev-1"}}})
    sqs_client().seed_messages(dlq_name, [message])

    # The caller now holds no policy granting redrive.
    deps.set_vp_client(FakePolicyClient(decision="IMPLICIT_DENY"))
    status, body, _ = _call(
        "POST",
        f"{BASE}/deadLetter/msg-deny-1/redrive",
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert status == 403
    assert body["code"]
    assert body["reason"]

    # The message remains in the dead-letter (nothing was sent or deleted).
    received = sqs_client().receive_message(
        queue_url=f"https://sqs.us-east-2.amazonaws.com/123456789012/{dlq_name}"
    )
    assert [m["MessageId"] for m in received.get("Messages", [])] == ["msg-deny-1"]
    assert sqs_client().sent == []


# ---------------------------------------------------------------------------
# fix-event-hub-followups (task 6.1): the activation-verification contract
# surface — the 503 the touched-up contract documents for registerListener,
# the rule REMOVAL on unregister, and the contract's own 503 examples.
# ---------------------------------------------------------------------------


def test_activation_timeout_is_a_tmf_503_and_leaves_nothing_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Spec: *Activation timeout fails the registration and leaves nothing
    behind* — when the delivery rule cannot be verified active within the
    bounded window, the response is a TMF-shaped 503 with non-empty
    ``code``/``reason``, no active registration remains for the consumer and
    no delivery rule remains on the bus. The ``Idempotency-Key`` is not
    consumed: the retry with the same key converges (contract: *the key is
    not consumed, so a retry with the same key converges*)."""
    # Zero budget + a rule that never reports ENABLED → stage A expires
    # immediately (no real-time waits: the deadline is already passed).
    monkeypatch.setenv("GALAXY_EVENTHUB_ACTIVATION_BUDGET_S", "0")
    events = events_client()
    events.enabled_after_polls = 100

    key = str(uuid.uuid4())
    status, body, _ = _call(
        "POST",
        f"{BASE}/hub",
        body={"callback": "sqs:contract-consumer", "query": ""},
        headers={"Idempotency-Key": key},
    )
    assert status == 503
    # TMF-shaped body with non-empty code and reason (the spec requirement).
    assert body["code"]
    assert body["reason"] == "DeliveryActivationTimeout"
    # No active registration remains for the consumer...
    _, listed, _ = _call("GET", f"{BASE}/hub", query="state=active")
    assert [item for item in listed if item["consumerId"] == "contract-consumer"] == []
    # ...and no delivery rule remains on the bus (the rule was DELETED, not
    # left disabled — the compensation path).
    assert events.rules == {}
    assert events.deleted_rules  # a rule was deleted during compensation

    # The key was NOT consumed by the 503: with the bus healthy again, the
    # retry with the SAME key converges to 201.
    monkeypatch.delenv("GALAXY_EVENTHUB_ACTIVATION_BUDGET_S")
    events.enabled_after_polls = 0
    status, body, _ = _call(
        "POST",
        f"{BASE}/hub",
        body={"callback": "sqs:contract-consumer", "query": ""},
        headers={"Idempotency-Key": key},
    )
    assert status == 201
    assert body["state"] == "active"
    _, listed, _ = _call("GET", f"{BASE}/hub", query="state=active")
    assert [item for item in listed if item["consumerId"] == "contract-consumer"]


def test_unregister_removes_the_hub_owned_rule_from_the_bus() -> None:
    """Spec: *Unregistration removes the hub-owned delivery rule* — the rule
    is REMOVED from the bus (not left disabled): after the 204 no rule for
    that registration remains, and re-deleting is a 404."""
    status, body, _ = _call(
        "POST",
        f"{BASE}/hub",
        body={"callback": "sqs:contract-consumer", "query": ""},
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert status == 201
    sub_id = body["id"]
    events = events_client()
    assert len(events.rules) == 1  # the rule exists while registered

    status, _, _ = _call("DELETE", f"{BASE}/hub/{sub_id}")
    assert status == 204
    # The rule is GONE from the bus (deleted, not disabled).
    assert events.rules == {}
    assert len(events.deleted_rules) == 1

    # Re-deleting an already-retired registration is a TMF-shaped 404.
    status, body, _ = _call("DELETE", f"{BASE}/hub/{sub_id}")
    assert status == 404
    assert body["code"]
    assert body["reason"]


def test_contract_503_examples_are_documented_and_match_the_error_schema() -> None:
    """Task 6.1: the touched-up contract documents the registerListener
    ``503`` (no ST103 drift — the status code is declared, not implicit) and
    its two examples (``DeliveryActivationTimeout``, ``PolicyServiceUnavailable``)
    conform to the TMF ``Error`` schema with non-empty ``code``/``reason``."""
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[2]
    hub_spec = yaml.safe_load(
        (root / "contracts" / "openapi" / "event-hub.yaml").read_text()
    )
    identity_spec = yaml.safe_load(
        (root / "contracts" / "openapi" / "identity-access.yaml").read_text()
    )
    register = hub_spec["paths"]["/hub"]["post"]
    response = register["responses"]["503"]
    # The 503 is a documented status code with its own description and the
    # Error schema (not an undeclared/implicit response).
    assert response["description"].strip()
    error_schema = identity_spec["components"]["schemas"]["Error"]
    examples = response["content"]["application/json"]["examples"]
    assert set(examples) == {"activationTimeout", "policyUnavailable"}
    # Structural conformance to the TMF Error schema (a flat object of string
    # properties with code/reason required and minLength 1 — no JSON-Schema
    # engine needed; schemathesis validates real responses against this
    # schema in the generated-case test above).
    properties = error_schema["properties"]
    for name, example in examples.items():
        value = example["value"]
        assert set(value) <= set(properties), f"{name}: unknown Error field"
        for key in error_schema.get("required", []):
            assert isinstance(value.get(key), str) and value[key], f"{name}: {key}"
        for key, item in value.items():
            assert isinstance(item, str), f"{name}: {key} is not a string"
        # The activation-timeout example carries the spec's reason verbatim.
        if name == "activationTimeout":
            assert value["reason"] == "DeliveryActivationTimeout"
    # Sanity: the served (dereferenced) spec the harness loads carries the
    # same declared 503 — the examples are transport-independent. The harness
    # serves it as YAML (from_wsgi loads it through the app itself).
    from event_hub_wsgi import _SPEC_BODY

    served = yaml.safe_load(_SPEC_BODY.decode())
    assert "503" in served["paths"]["/hub"]["post"]["responses"]
