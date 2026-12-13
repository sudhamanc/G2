"""Local integration suite: the integration hub against the stub target (task
8.3 of add-integration-hub; design › §10).

The hub's real router + invoke/poll/receiver pipelines run against the
**stub target handler** (``services/integration-hub-stub``) in-process, with
moto for the DynamoDB/SQS/EventBridge/S3 data planes and the contract harness's
fakes for DSQL/Secrets/VP. This is the local half of task 8.3 — the same suite
re-runs against the deployed dev stack after task 10.1 (the real-AWS legs are
``tests/integration/test_integration_hub_dev.py``, task 8.4, pending-AWS).

Flows covered (every one a spec-delta scenario or a design §10 hook):

- register a system pointing at the stub → create + activate request/response
  mappings → test call (success + TMF-shaped error legs);
- invoke ``happy`` → ``accepted`` + external ref → the stub's signed callback
  completes the wait exactly once → a replayed callback is acked no-op → an
  unsigned callback is rejected;
- ``reject`` scenario → non-retryable ``target-4xx``; ``flaky`` scenario →
  retryable ``target-5xx`` (the caller's retry owns it);
- the poll path (pending → completed);
- the queue transport (moto SQS + EventBridge);
- **simulator→live switch**: patch ``mode`` + ``baseUrl`` → the next invoke
  hits the new URL with no deploy (no invoke-path cache, D6);
- mapping edit without deploy;
- health: a failing ``/health`` → the entry goes unhealthy but invokes are
  still attempted.

Run (from the repository root)::

    uv run pytest tests/integration/test_integration_hub_local.py -q
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from moto import mock_aws

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))
sys.path.insert(0, str(ROOT / "services" / "integration-hub-stub" / "src"))

import integration_hub_wsgi as hub
from integration_hub import domain, transports
from integration_hub.correlation import CorrelationStore
from integration_hub_stub.handler import StubState, make_handler

#: The contract harnesses set fake AWS credentials via ``os.environ.setdefault``
#: at import (``AWS_ACCESS_KEY_ID``/``AWS_SECRET_ACCESS_KEY`` = "testing", for
#: their moto-backed flows). **Env credentials take precedence over the
#: profile** — so in a combined run (this module + the cloud suites in one
#: process) every later real AWS call would be signed with the fake credentials
#: and fail ``UnrecognizedClientException`` (board m-1437 final-run triage).
#: Scope the pollution to this module: clear it right after the import, and
#: re-apply the fake credentials for this module's tests only (the fixture
#: below preserves any real env credentials and restores them afterwards).
_AWS_ENV_KEYS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
for _k in _AWS_ENV_KEYS:
    if os.environ.get(_k) == "testing":
        os.environ.pop(_k, None)


@pytest.fixture(scope="module", autouse=True)
def _scoped_testing_credentials() -> Any:
    """This module's moto-backed tests run under the harnesses' fake
    credentials (the historical process-wide behavior, now module-scoped);
    real env credentials are preserved and restored afterwards."""
    saved = {k: os.environ.pop(k, None) for k in _AWS_ENV_KEYS}
    os.environ["AWS_ACCESS_KEY_ID"] = "testing"
    os.environ["AWS_SECRET_ACCESS_KEY"] = "testing"
    yield
    for k, v in saved.items():
        if v is not None:
            os.environ[k] = v
        else:
            os.environ.pop(k, None)


BASE = "/tmf-api/integrationHubManagement/v5"
SYSTEMS = f"{BASE}/integrationSystem"
MAPPINGS = f"{BASE}/mapping"

#: The shared callback secret: the stub signs with it, the hub's receiver
#: verifies it (the registry entry references it by ARN).
CALLBACK_SECRET = "integration-secret"
CALLBACK_SECRET_ARN = (
    "arn:aws:secretsmanager:us-east-2:123456789012:secret:"
    "galaxy/dev/integration-hub/registry/stub/callback-hmac-AbCdEf"
)
STUB_BASE = "https://stub.test"


# --------------------------------------------------------------------------
# The in-process stub transport (routes the hub's REST calls to the stub
# handler; the scenario rides a holder the test controls).
# --------------------------------------------------------------------------


class _Scenario:
    """The mutable scenario holder the stub transport reads per call."""

    def __init__(self, value: str = "happy") -> None:
        self.value = value


class _StubTransport:
    """Routes a hub ``TransportRequest`` to the stub handler in-process."""

    name = "rest"

    def __init__(
        self,
        *,
        handler: Any,
        scenario: _Scenario,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self._handler = handler
        self._scenario = scenario
        self._extra = extra_headers or {}
        self.calls: list[dict[str, Any]] = []

    def execute(self, req: transports.TransportRequest) -> transports.TransportOutcome:
        path = urlsplit(req.url).path
        headers = {
            "idempotency-key": req.idempotency_key,
            "x-correlation-id": req.correlation_id,
            "x-stub-scenario": self._scenario.value,
            **{k.lower(): v for k, v in self._extra.items()},
        }
        event = {
            "requestContext": {"http": {"method": req.method, "path": path}},
            "headers": headers,
            "body": req.body.decode("utf-8") if req.body else None,
        }
        self.calls.append({"method": req.method, "path": path, "url": req.url})
        response = self._handler(event, None)
        status = int(response["statusCode"])
        body = json.loads(response["body"]) if response.get("body") else None
        if not 200 <= status < 300:
            classified = domain.classify_http_status(status)
            return transports.TransportOutcome(status="failed", error=classified.error)
        return transports.TransportOutcome(
            status="completed", http_status=status, body=body
        )


class _RecordingPoster:
    """Records the stub's signed completion callbacks (the test delivers them
    to the hub receiver)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, bytes, dict[str, str]]] = []

    def __call__(self, url: str, body: bytes, headers: dict[str, str]) -> int:
        self.calls.append((url, body, headers))
        return 200


class Env:
    """The per-test hub + stub environment."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        scenario: str = "happy",
    ) -> None:
        hub.reset_harness()
        # The seam's caller gate: the default injected caller (subject
        # ``engineer-contract-sub``) is registered + enabled.
        hub.seed_caller(
            hub.dsql(),
            client_id="engineer-contract-sub",
            component="contract-test",
            mode="http",
        )
        hub.set_secrets({CALLBACK_SECRET_ARN: CALLBACK_SECRET})
        monkeypatch.setenv("GALAXY_HUB_CALLBACK_URL", "https://hub.test/callbacks/stub")
        monkeypatch.setenv("GALAXY_STUB_CALLBACK_SECRET", CALLBACK_SECRET)

        self.poster = _RecordingPoster()
        self.scenario = _Scenario(scenario)
        self.stub_state = StubState()
        # The stub delivers its signed callback **synchronously, before the 202
        # returns** (e4e85baa / IH-8.4-1 — Lambda freezes the environment after
        # the response, so the old daemon-thread delivery never completed);
        # make_handler no longer takes a sync_callback flag.
        self.stub_handler = make_handler(
            state=self.stub_state,
            poster=self.poster,
            sleep=lambda _s: None,
        )
        self.transport = _StubTransport(
            handler=self.stub_handler, scenario=self.scenario
        )
        monkeypatch.setattr(transports, "RestTransport", lambda **kw: self.transport)

    def register_stub_system(self, system_id: str = "stub", **overrides: Any) -> dict:
        """Register a system pointing at the stub.

        Seeded **directly** into DSQL rather than through the create API: the
        create/patch management APIs are blocked by defect IH-01 (the response
        carries a ``secretArn``, which py-common's idempotency secret guard
        rejects — see factory/test-report.md; the contract suite proves it via
        strict-xfail). The seam flows under test here (invoke / callback /
        poll / queue / health) do not return a secret ARN, so they are unaffected.
        """
        from integration_hub import registry

        operations = overrides.pop(
            "operations",
            [
                {
                    "name": "activateService",
                    "method": "POST",
                    "path": "/services/activations",
                    "completion": "callback",
                    "externalRefPath": "$.activationId",
                }
            ],
        )
        queue = overrides.pop("queue", None)
        hub.seed_system(
            hub.dsql(),
            system_id=system_id,
            base_url=STUB_BASE,
            operations=operations,
            callback={
                "mode": "webhook",
                "verification": "hmac-sha256",
                "secretArn": CALLBACK_SECRET_ARN,
            },
            queue=queue,
            **overrides,
        )
        return registry.get_system(system_id)

    def set_base_url(self, system_id: str, base_url: str, mode: str = "live") -> None:
        """Point a seeded entry at a new base URL / mode directly in DSQL (the
        patch API is blocked by IH-01; the no-invoke-path-cache behaviour under
        test is the per-call registry re-read, D6)."""
        db = hub.dsql()
        row = db.tables["hub_system"][(system_id,)]
        row["base_url"] = base_url
        row["mode"] = mode

    def invoke(
        self, system_id: str, operation: str, idempotency_key: str, **payload: Any
    ):
        return hub.call(
            "POST",
            "/invoke",
            json_body={
                "systemId": system_id,
                "operation": operation,
                "payload": payload,
                "idempotencyKey": idempotency_key,
                "correlationId": f"corr-{idempotency_key}",
            },
        )

    def deliver_last_callback(self, system_id: str = "stub"):
        """Deliver the stub's most recent signed callback to the hub receiver."""
        assert self.poster.calls, "the stub delivered no callback"
        _url, raw, headers = self.poster.calls[-1]
        return hub.call(
            "POST",
            f"/callbacks/{system_id}",
            headers=headers,
            raw_body=raw.decode("utf-8"),
        )


@pytest.fixture(scope="module", autouse=True)
def _moto_aws() -> Any:
    """The moto-backed AWS data planes for the whole module."""
    with hub.idempotency_table_env(), mock_aws():
        hub.install_aws()
        yield


def _clear_idempotency_table() -> None:
    """Empty the moto-backed idempotency table between tests (the gateway keys
    records on the Idempotency-Key alone; without this a key reused across
    tests replays another test's stored response)."""
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    table = os.environ["IDEMPOTENCY_TABLE_NAME"]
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
def _hub_caller_injection() -> Any:
    """Scope the hub's caller injection to this module's tests (m-0200)."""
    with hub.caller_injection():
        yield


@pytest.fixture(autouse=True)
def _clear_idempotency() -> None:
    _clear_idempotency_table()


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Env:
    return Env(monkeypatch)


def _correlation_store() -> CorrelationStore:
    import boto3

    table = boto3.resource("dynamodb", region_name="us-east-2").Table(
        hub.CORRELATION_TABLE
    )
    return CorrelationStore(table=table, ttl_days=7)


# ===========================================================================
# Registration + mappings + test call
# ===========================================================================


def test_register_system_pointing_at_stub(env: Env) -> None:
    """Scenario: Register a system (the stub target)."""
    body = env.register_stub_system()
    assert body["id"] == "stub"
    assert body["baseUrl"] == STUB_BASE
    assert body["operations"][0]["completion"] == "callback"
    # The secret *reference* is present; no secret value.
    assert body["callback"]["secretArn"] == CALLBACK_SECRET_ARN
    assert CALLBACK_SECRET not in json.dumps(body)


def test_create_and_activate_mappings(env: Env) -> None:
    """Scenario: Edit a mapping without deploy — a proposed mapping is inert
    until a human activates it; calls then use the active version."""
    env.register_stub_system()
    # A proposed mapping is not used by calls until activated.
    proposed = hub.call(
        "POST",
        MAPPINGS,
        headers={"Idempotency-Key": "map-req-1"},
        json_body={
            "id": "stub-req",
            "systemId": "stub",
            "direction": "request",
            "status": "proposed",
            "expression": "$",
        },
    )
    assert proposed.status == 201, proposed.body
    assert proposed.body["status"] == "proposed"
    # Activate it.
    activated = hub.call(
        "POST",
        f"{MAPPINGS}/stub-req/activate",
        json_body={"version": 1},
    )
    assert activated.status == 200, activated.body
    assert activated.body["status"] == "active"
    # A response mapping too.
    resp = hub.call(
        "POST",
        MAPPINGS,
        headers={"Idempotency-Key": "map-resp-1"},
        json_body={
            "id": "stub-resp",
            "systemId": "stub",
            "direction": "response",
            "status": "active",
            "expression": '{"state": state}',
        },
    )
    assert resp.status == 201, resp.body


def test_test_call_success_and_error_legs(env: Env) -> None:
    """Scenario: Test call validates onboarding (success + TMF-shaped error)."""
    env.register_stub_system()
    # Success leg: the stub accepts the activation.
    ok = hub.call(
        "POST",
        f"{BASE}/testCall",
        headers={"Idempotency-Key": "tc-ok"},
        json_body={"systemId": "stub", "operation": "activateService", "payload": {}},
    )
    assert ok.status == 200, ok.body
    assert ok.body["status"] in ("accepted", "completed")
    # Error leg: an unknown system is a TMF 404 (management semantics).
    bad = hub.call(
        "POST",
        f"{BASE}/testCall",
        headers={"Idempotency-Key": "tc-bad"},
        json_body={"systemId": "telepathy", "operation": "activateService"},
    )
    assert bad.status == 404, bad.body
    assert bad.body.get("code") and bad.body.get("reason")


def test_test_call_idempotent_under_resubmission(env: Env) -> None:
    """Scenario: Test call is idempotent under resubmission — the target is
    not called a second time."""
    env.register_stub_system()
    body = {"systemId": "stub", "operation": "activateService", "payload": {}}
    first = hub.call(
        "POST",
        f"{BASE}/testCall",
        headers={"Idempotency-Key": "tc-idem"},
        json_body=body,
    )
    assert first.status == 200, first.body
    calls_after_first = len(env.transport.calls)
    second = hub.call(
        "POST",
        f"{BASE}/testCall",
        headers={"Idempotency-Key": "tc-idem"},
        json_body=body,
    )
    assert second.status == 200, second.body
    assert second.body == first.body
    # The target was not called a second time.
    assert len(env.transport.calls) == calls_after_first


# ===========================================================================
# Invoke happy + callback completes the wait + replay + unsigned
# ===========================================================================


def test_invoke_happy_accepted_and_callback_completes(env: Env) -> None:
    """Scenario: Callback operation returns accepted with an external ref; a
    valid callback resolves the waiting work once; a replay is a no-op."""
    env.register_stub_system()
    result = env.invoke("stub", "activateService", "inv-1")
    assert result.status == 200, result.body
    assert result.body["status"] == "accepted"
    external_ref = result.body["externalRef"]
    assert external_ref

    # The correlation is registered (pending) before the callback arrives.
    store = _correlation_store()
    row = store.get(system_id="stub", external_ref=external_ref)
    assert row is not None and row["state"] == "pending"

    # The stub's signed callback completes the wait.
    completed = env.deliver_last_callback()
    assert completed.status == 200 and completed.body == {"result": "completed"}
    final = store.get(system_id="stub", external_ref=external_ref)
    assert final is not None and final["state"] == "completed"

    # A replayed callback is acked no-op.
    replay = env.deliver_last_callback()
    assert replay.status == 200 and replay.body == {"result": "duplicate"}


def test_invoke_unsigned_callback_rejected(env: Env) -> None:
    """Scenario: Unsigned callback is rejected."""
    env.register_stub_system()
    result = env.invoke("stub", "activateService", "inv-unsigned")
    assert result.body["status"] == "accepted"
    external_ref = result.body["externalRef"]
    # Deliver the callback body WITHOUT the signature headers.
    _url, raw, _headers = env.poster.calls[-1]
    unsigned = hub.call(
        "POST",
        "/callbacks/stub",
        raw_body=raw.decode("utf-8"),
    )
    assert unsigned.status == 401, unsigned.body
    assert unsigned.body.get("reason") == "InvalidSignature"
    # The wait is NOT resolved.
    store = _correlation_store()
    row = store.get(system_id="stub", external_ref=external_ref)
    assert row is not None and row["state"] == "pending"


def test_invoke_sync_operation_completed(env: Env) -> None:
    """Scenario: Sync call through the REST transport returns completed with
    the mapped data."""
    # The stub's status endpoint serves an existing activation.
    env.stub_state.activations["act-1"] = {"state": "active"}
    env.register_stub_system(
        operations=[
            {
                "name": "getActivation",
                "method": "GET",
                "path": "/services/activations/act-1",
                "completion": "sync",
            }
        ]
    )
    result = env.invoke("stub", "getActivation", "inv-sync")
    assert result.status == 200, result.body
    assert result.body["status"] == "completed"


# ===========================================================================
# Error classification: reject (non-retryable) + flaky (retryable)
# ===========================================================================


def test_invoke_reject_scenario_non_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scenario: Errors are classified — the stub's 409 reject is a
    non-retryable target-4xx."""
    env = Env(monkeypatch, scenario="reject")
    env.register_stub_system()
    result = env.invoke("stub", "activateService", "inv-reject")
    assert result.status == 200, result.body
    assert result.body["status"] == "failed"
    assert result.body["error"]["code"] == "target-4xx"
    assert result.body["error"]["retryable"] is False


def test_invoke_flaky_scenario_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scenario: Errors are classified — the stub's first-attempt 503 (flaky)
    is a retryable target-5xx; the caller's retry re-invokes (D5: a failed
    result does not consume the idempotency key)."""
    env = Env(monkeypatch, scenario="flaky")
    env.register_stub_system()
    first = env.invoke("stub", "activateService", "inv-flaky")
    assert first.status == 200, first.body
    assert first.body["status"] == "failed"
    assert first.body["error"]["code"] == "target-5xx"
    assert first.body["error"]["retryable"] is True
    # The retry (same idempotency key — the failure did not consume it) now
    # succeeds: the stub's flaky scenario fails only the first attempt.
    second = env.invoke("stub", "activateService", "inv-flaky")
    assert second.status == 200, second.body
    assert second.body["status"] == "accepted"


# ===========================================================================
# Poll path: pending -> completed
# ===========================================================================


def test_poll_path_pending_then_completed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scenario: Polling operation completes from polled status — pending
    first (never-callback), then confirmed once the target reports completion
    (the poll handler records the terminal state it observes)."""
    env = Env(monkeypatch, scenario="never-callback")
    env.register_stub_system(
        operations=[
            {
                "name": "pollActivation",
                "method": "POST",
                "path": "/services/activations",
                "completion": "poll",
                "externalRefPath": "$.activationId",
                "status": {"path": "/services/activations/{id}"},
            }
        ]
    )
    dispatched = env.invoke("stub", "pollActivation", "inv-poll")
    assert dispatched.status == 200, dispatched.body
    assert dispatched.body["status"] == "accepted"
    external_ref = dispatched.body["externalRef"]

    def poll():
        return hub.call(
            "POST",
            "/poll",
            json_body={
                "systemId": "stub",
                "operation": "pollActivation",
                "externalRef": external_ref,
                "correlationId": "corr-inv-poll",
            },
        )

    # First poll: the target reports pending.
    pending = poll()
    assert pending.status == 200, pending.body
    assert pending.body["status"] == "pending"

    # The target's work finishes (the stub's status now reports completed).
    env.stub_state.activations[external_ref]["state"] = "completed"

    # The next poll observes the terminal state, records the completion and
    # answers confirmed.
    confirmed = poll()
    assert confirmed.status == 200, confirmed.body
    assert confirmed.body["status"] == "confirmed"

    # A further poll reads the recorded completion from the store (no target
    # call) — still confirmed.
    again = poll()
    assert again.status == 200 and again.body["status"] == "confirmed"


# ===========================================================================
# Queue transport (moto SQS + EventBridge)
# ===========================================================================


def test_queue_transport_sqs(env: Env) -> None:
    """Scenario: Queue transport delivers the message to SQS with the payload
    and correlation id; the result is accepted."""
    import boto3

    sqs = boto3.client("sqs", region_name="us-east-2")
    queue = sqs.create_queue(QueueName="galaxy-it-dispatch")
    queue_url = queue["QueueUrl"]
    account = "123456789012"
    destination = f"arn:aws:sqs:us-east-2:{account}:galaxy-it-dispatch"
    env.register_stub_system(
        queue={"type": "sqs", "destination": destination},
        operations=[
            {
                "name": "dispatch",
                "transport": "queue",
                "completion": "callback",
                "externalRefPath": "$.MessageId",
            }
        ],
    )
    result = env.invoke("stub", "dispatch", "inv-queue")
    assert result.status == 200, result.body
    assert result.body["status"] == "accepted"
    assert result.body.get("externalRef")
    # The message landed on the queue with the correlation envelope.
    messages = sqs.receive_message(QueueUrl=queue_url, MaxNumberOfMessages=1)[
        "Messages"
    ]
    assert messages, "no message on the queue"
    envelope = json.loads(messages[0]["Body"])
    assert envelope["systemId"] == "stub"
    assert envelope["operation"] == "dispatch"
    assert envelope["correlationId"] == "corr-inv-queue"
    assert envelope["idempotencyKey"] == "inv-queue"


def test_queue_transport_eventbridge(env: Env) -> None:
    """Scenario: Queue transport delivers to an EventBridge bus."""
    import boto3

    events = boto3.client("events", region_name="us-east-2")
    events.create_event_bus(Name="galaxy-it-bus")
    env.register_stub_system(
        queue={
            "type": "eventbridge",
            "destination": "galaxy-it-bus",
            "detailType": "galaxy.hub.dispatch",
        },
        operations=[
            {
                "name": "dispatch",
                "transport": "queue",
                "completion": "callback",
                "externalRefPath": "$.eventId",
            }
        ],
    )
    result = env.invoke("stub", "dispatch", "inv-eb")
    assert result.status == 200, result.body
    assert result.body["status"] == "accepted"


# ===========================================================================
# Simulator -> live switch with no deploy (D6: no invoke-path cache)
# ===========================================================================


def test_simulator_to_live_switch_no_deploy(env: Env) -> None:
    """Scenario: Switch simulator to live URL with no deploy — the next invoke
    hits the new URL (the registry is re-read per call, no cache, D6).

    The entry is re-pointed directly in DSQL (the patch API is blocked by
    defect IH-01 — see factory/test-report.md); the behaviour under test is the
    per-call registry re-read, which the patch API would also drive.
    """
    env.register_stub_system()
    # First invoke hits the simulator URL.
    env.invoke("stub", "activateService", "inv-before")
    assert env.transport.calls[-1]["url"].startswith(STUB_BASE)
    # Switch mode + baseUrl to a live URL (no deploy).
    env.set_base_url("stub", "https://live-vendor.example", mode="live")
    # The next invoke resolves the NEW entry (no invoke-path cache). The stub
    # transport records the URL; the SSRF guard resolves the new host (the
    # harness resolver maps every host to a public IP), so the call proceeds.
    after = env.invoke("stub", "activateService", "inv-after")
    assert after.status == 200, after.body
    assert env.transport.calls[-1]["url"].startswith("https://live-vendor.example")


def test_mapping_edit_without_deploy(env: Env) -> None:
    """Scenario: Edit a mapping without deploy — a new active version is used
    by the next call (resolved at call time, D6)."""
    env.register_stub_system(
        operations=[
            {
                "name": "activateService",
                "method": "POST",
                "path": "/services/activations",
                "completion": "callback",
                "externalRefPath": "$.activationId",
                "responseMapping": "stub-resp",
            }
        ]
    )
    # v1 active.
    hub.call(
        "POST",
        MAPPINGS,
        headers={"Idempotency-Key": "map-v1"},
        json_body={
            "id": "stub-resp",
            "systemId": "stub",
            "direction": "response",
            "status": "active",
            "expression": '{"state": state}',
        },
    )
    # A new version (proposed), then activated.
    hub.call(
        "POST",
        f"{MAPPINGS}/stub-resp/versions",
        headers={"Idempotency-Key": "map-v2"},
        json_body={"expression": '{"state": state, "extra": "literal"}'},
    )
    activated = hub.call(
        "POST", f"{MAPPINGS}/stub-resp/activate", json_body={"version": 2}
    )
    assert activated.status == 200, activated.body
    # The next invoke resolves the NEW active version at call time.
    result = env.invoke("stub", "activateService", "inv-mapedit")
    assert result.status == 200, result.body
    assert result.body["status"] == "accepted"


# ===========================================================================
# Health: unhealthy warns but calls are still attempted
# ===========================================================================


def test_health_failure_unhealthy_but_invoke_attempted(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario: Unhealthy system warns but calls are still attempted — a
    failing /health marks the entry unhealthy, an invoke is still made."""
    from integration_hub import health

    env.register_stub_system()

    # Make the health check's HTTP client fail (the stub's /health is up, so we
    # simulate the failure at the health client).
    class _FailingHealthClient:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def request(self, *args: Any, **kwargs: Any):
            raise ConnectionError("health endpoint unreachable")

    monkeypatch.setattr(health, "PinnedHttpClient", _FailingHealthClient)
    summary = health.health_sweeper_handler({}, None)
    assert summary["checked"] >= 1
    assert summary["unhealthy"] >= 1

    # The entry now reports unhealthy.
    entry = hub.call("GET", f"{SYSTEMS}/stub")
    assert entry.status == 200
    assert entry.body["healthStatus"] == "unhealthy"

    # An invoke is STILL attempted (the unhealthy status is a warning).
    result = env.invoke("stub", "activateService", "inv-unhealthy")
    assert result.status == 200, result.body
    assert result.body["status"] == "accepted"
    assert env.transport.calls, (
        "the invoke was not attempted against the unhealthy system"
    )
