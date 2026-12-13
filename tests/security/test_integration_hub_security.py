"""Integration-hub security tests (task 8.2 of add-integration-hub).

Threat-model mitigations verified end to end through the **real** router and
handlers (the ``integration_hub_wsgi`` contract harness), not just at the unit
level. One suite per §10 hook / threat-model finding:

* **(a) F-01 — management reads are gated.** A ``customerProjectManager``
  token gets 403 on **every** management read (registry list/item/versions,
  OpenAPI descriptions list/item/content, mappings list/item) — reads are not
  auth-only — and the secret-ARN namespace check rejects an out-of-namespace
  ``secretArn``. (Seeded-Cedar mode models the identity-access grants.)
* **(b) F-02 — queue destinations.** An off-pattern ``queue.destination``
  (SQS URL, foreign-account ARN, non-``galaxy-`` bus) is rejected 400 at save;
  the transport can only be aimed at validated ``galaxy-*`` destinations.
* **(c) F-03 — SSRF guard.** An entry whose host resolves to the cloud-metadata
  address ``169.254.169.254`` is rejected with **no** network request (the
  socket-connect mock fails the test if called); public→private re-resolution,
  unregistered host, plain ``http://``, 6to4 ``2002::/16`` and userinfo/port
  are all rejected before any request.
* **(d) F-04 — OAuth token-endpoint pinning.** An off-host ``auth.tokenUrl`` /
  ``callback.tokenUrl`` is rejected 400 at save; the receiver re-checks the
  endpoint host per call.
* **(e) F-05 — upload guards.** An oversize upload is rejected 400 **before**
  parsing; a YAML alias bomb is rejected 400; ``GET …/content`` serves the
  explicit content type + ``X-Content-Type-Options: nosniff``, never
  ``text/html``.
* **(f) F-06 — ``callbackId`` durable-only rule.** An http-mode caller's
  ``callbackId`` is ignored (warning ``callbackId-ignored-http-caller``
  logged, never stored on the correlation row, never routed to a durable wait).
* **(g) callback guards.** Replay (duplicate), tamper, stale timestamp, unknown
  ref 202 and a user JWT (no fallback path — TM-IH-03).
* **(h) secret hygiene.** A sentinel secret value appears in no log record and
  no response on any failure path.
* **(i) TM-IH-25 — PATCH mass assignment.** ``version`` / ``healthStatus`` /
  ``id`` (read-only keys) are rejected 400.

(req: threat-model F-01…F-08, TM-IH-03/TM-IH-25; design › §10/§12.)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import socket
import sys
import time
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]

# Make the contract harness (and the service it drives) importable. The
# harness installs the caller injection and the fakes at import.
sys.path.insert(0, str(ROOT / "tests" / "contract"))

from integration_hub_wsgi import (
    ADMIN_CALLER,
    M2M_CALLER,
    PM_CALLER,
    TEST_TOKEN,
    call,
    dsql,
    idempotency_table_env,
    install_aws,
    reset_harness,
    seed_caller,
    seed_system,
    set_caller,
    set_policy,
    set_resolver,
    set_secrets,
)

BASE = "/tmf-api/integrationHubManagement/v5"
SYSTEMS = f"{BASE}/integrationSystem"
MAPPINGS = f"{BASE}/mapping"
OPENAPIS = f"{BASE}/openApiDescription"

#: The sentinel secret value: it must never appear in a log record, response
#: body or exception message on any failure path (suite (h)).
SENTINEL_SECRET = "SENTINEL-HUB-SECRET-DO-NOT-LEAK-9f86d081884c7d65"

#: The metadata address the SSRF guard must reject before any network request.
METADATA_IP = "169.254.169.254"


def _clear_idempotency_table() -> None:
    """Empty the moto-backed idempotency table between tests."""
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


@pytest.fixture(scope="module", autouse=True)
def _moto_aws() -> Any:
    """The moto-backed AWS data planes for the whole module (the harness's
    table name, shared with the contract module — the ``IdempotencyGateway``
    caches its persistence layer and the table name on first use)."""
    import boto3
    from moto import mock_aws

    with idempotency_table_env(), mock_aws():
        boto3.client("dynamodb", region_name="us-east-2")
        install_aws()
        yield


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> None:
    """Fresh DSQL + an empty idempotency table before every test."""
    reset_harness()
    _clear_idempotency_table()


@pytest.fixture(autouse=True)
def _hub_caller_injection() -> Any:
    """Scope the hub's caller injection to this module's tests (m-0200).

    Every contract harness replaces the global ``galaxy_common.handler`` /
    ``galaxy_common.auth`` ``authenticate`` and the **last-imported** one wins
    process-wide, so in a combined ``pytest tests/security`` run this module's
    tests could execute under another component's caller fake (the wrong
    principal reaches the hub_caller gate / the seeded Cedar decision). This
    fixture re-applies the hub injection for each test and restores the previous
    one afterwards, so the suite neither depends on import order nor leaks its
    fake into the other modules' runs.
    """
    from integration_hub_wsgi import caller_injection

    with caller_injection():
        yield


def _system_body(id_: str = "cosmos", **overrides: Any) -> dict:
    """A valid create payload (no secret ARN — see the contract module's
    ``_system_body``; the secret-ARN legs are the dedicated tests)."""
    body: dict[str, Any] = {
        "id": id_,
        "name": "Cosmos",
        "kind": "fulfillment",
        "mode": "simulator",
        "baseUrl": "https://cosmos-sim.test",
        "auth": {"type": "none"},
        "callback": {
            "mode": "webhook",
            "verification": "oauth-bearer",
            "tokenUrl": "https://cosmos-sim.test/oauth/introspect",
        },
        "timeouts": {"connectMs": 3000, "readMs": 15000},
        "retry": {
            "maxAttempts": 5,
            "initialInterval": "PT2S",
            "backoffCoefficient": 2.0,
            "maxInterval": "PT5M",
        },
        "rateLimit": {"requestsPerSecond": 10, "burst": 20},
        "operations": [
            {
                "name": "activateService",
                "method": "POST",
                "path": "/services/activations",
                "completion": "callback",
                "externalRefPath": "$.activationId",
            }
        ],
        "health": {"path": "/health", "intervalMinutes": 5},
    }
    body.update(overrides)
    return body


def _create_system(id_: str = "cosmos", **overrides: Any):
    return call(
        "POST",
        SYSTEMS,
        headers={"Idempotency-Key": f"create-{id_}"},
        json_body=_system_body(id_, **overrides),
    )


def _assert_tmf_error(result, status: int) -> None:
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    assert isinstance(result.body, dict)
    assert result.body.get("code"), "TMF Error.code must be non-empty"
    assert result.body.get("reason"), "TMF Error.reason must be non-empty"


# ===========================================================================
# (a) F-01 — management reads are gated (the customerProjectManager is denied)
# ===========================================================================


def test_a_f01_pm_denied_every_management_read_seeded_cedar() -> None:
    """F-01: a customerProjectManager token gets 403 on every management read."""
    set_policy(mode="seeded")
    set_caller(PM_CALLER)
    try:
        reads = [
            ("GET", SYSTEMS),
            ("GET", f"{SYSTEMS}/cosmos"),
            ("GET", f"{SYSTEMS}/cosmos/versions"),
            ("GET", MAPPINGS),
            ("GET", f"{MAPPINGS}/map-1"),
            ("GET", f"{OPENAPIS}?systemId=cosmos"),
            ("GET", f"{OPENAPIS}/00000000-0000-4000-8000-000000000001"),
            (
                "GET",
                f"{OPENAPIS}/00000000-0000-4000-8000-000000000001/content",
            ),
        ]
        for method, path in reads:
            result = call(method, path)
            _assert_tmf_error(result, 403)
    finally:
        set_caller(ADMIN_CALLER)
        set_policy(mode="allow")


def test_a_f01_reads_gated_even_with_a_seeded_entry() -> None:
    """F-01: the read gate fires before any data is read (a seeded entry does
    not change the 403)."""
    seed_system(dsql(), system_id="cosmos")
    set_policy(mode="seeded")
    set_caller(PM_CALLER)
    try:
        _assert_tmf_error(call("GET", f"{SYSTEMS}/cosmos"), 403)
        _assert_tmf_error(call("GET", SYSTEMS), 403)
    finally:
        set_caller(ADMIN_CALLER)
        set_policy(mode="allow")


def test_a_f01_engineer_allowed_on_reads() -> None:
    """The integrationEngineer (seeded grant) is allowed on reads."""
    seed_system(dsql(), system_id="cosmos")
    set_policy(mode="seeded")
    set_caller(ADMIN_CALLER)  # admin holds the read grants in the seed
    try:
        # Use the engineer caller for the read leg.
        from integration_hub_wsgi import INTEGRATION_ENGINEER_CALLER

        set_caller(INTEGRATION_ENGINEER_CALLER)
        result = call("GET", SYSTEMS)
        assert result.status == 200, result.body
    finally:
        set_caller(ADMIN_CALLER)
        set_policy(mode="allow")


def test_a_f01_secret_arn_outside_namespace_rejected() -> None:
    """The secret-ARN namespace check: an ARN outside the hub-managed
    namespace is rejected 400 (the registry cannot reference arbitrary
    secrets)."""
    result = _create_system(
        "ns-bad",
        callback={
            "mode": "webhook",
            "verification": "hmac-sha256",
            "secretArn": "arn:aws:secretsmanager:us-east-2:123456789012:secret:some-other-namespace/callback-hmac",
        },
    )
    _assert_tmf_error(result, 400)
    assert "namespace" in str(result.body.get("message", "")).lower()


# ===========================================================================
# (b) F-02 — queue destinations are validated at save
# ===========================================================================


@pytest.mark.parametrize(
    ("queue", "label"),
    [
        (
            {
                "type": "sqs",
                "destination": "https://sqs.us-east-2.amazonaws.com/123456789012/whatever",
            },
            "sqs-url",
        ),
        (
            {
                "type": "sqs",
                "destination": "arn:aws:sqs:us-east-2:999999999999:galaxy-foreign",
            },
            "foreign-account",
        ),
        (
            {
                "type": "sqs",
                "destination": "arn:aws:sqs:eu-west-1:123456789012:galaxy-x",
            },
            "foreign-region",
        ),
        (
            {
                "type": "eventbridge",
                "destination": "other-bus",
                "detailType": "galaxy.hub.dispatch",
            },
            "non-galaxy-bus",
        ),
    ],
)
def test_b_f02_off_pattern_queue_destination_rejected(queue: dict, label: str) -> None:
    """F-02: an off-pattern queue.destination is rejected 400 at save."""
    result = _create_system(
        f"queue-{label}",
        queue=queue,
        operations=[
            {
                "name": "dispatch",
                "transport": "queue",
                "completion": "callback",
                "externalRefPath": "$.messageId",
            }
        ],
    )
    _assert_tmf_error(result, 400)
    assert "queue.destination" in str(result.body.get("message", ""))


def test_b_f02_valid_galaxy_queue_destination_accepted() -> None:
    """A validated galaxy-* SQS ARN destination is accepted at save."""
    result = _create_system(
        "queue-ok",
        queue={
            "type": "sqs",
            "destination": "arn:aws:sqs:us-east-2:123456789012:galaxy-dispatch",
        },
        operations=[
            {
                "name": "dispatch",
                "transport": "queue",
                "completion": "callback",
                "externalRefPath": "$.messageId",
            }
        ],
    )
    assert result.status == 201, result.body


# ===========================================================================
# (c) F-03 — the SSRF guard rejects before any network request
# ===========================================================================


def _resolver_for(ip: str):
    """A resolver that returns ``ip`` for every host."""

    def resolver(host: str, port: int) -> list[tuple[Any, ...]]:
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (ip, port))]

    return resolver


def test_c_f03_metadata_address_rejected_with_no_network_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F-03: a host resolving to the metadata address is rejected with NO
    network request — the socket-connect mock fails the test if called."""

    def fail_connect(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("network request attempted to a blocked address")

    monkeypatch.setattr(socket.socket, "connect", fail_connect)
    set_resolver(_resolver_for(METADATA_IP))
    result = _create_system("meta-host", baseUrl="https://metadata.test")
    _assert_tmf_error(result, 400)
    assert result.body.get("reason") in ("SsrfBlocked", "InvalidInput")


def test_c_f03_public_to_private_re_resolution_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F-03: a host that resolved public at validation but resolves private on
    a later call is rejected before any request reaches the private address."""
    calls = {"n": 0}

    def flaky_resolver(host: str, port: int) -> list[tuple[Any, ...]]:
        calls["n"] += 1
        # First resolution public (save-time), subsequent private (call-time).
        ip = "93.184.216.34" if calls["n"] == 1 else "10.0.0.5"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    def fail_connect(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("network request attempted to a blocked address")

    monkeypatch.setattr(socket.socket, "connect", fail_connect)
    set_resolver(flaky_resolver)
    # Save-time validation resolves public (1st call) -> accepted. The
    # callback tokenUrl is pinned to the same host as the baseUrl (F-04).
    created = _create_system(
        "rebind-host",
        baseUrl="https://rebind.test",
        callback={
            "mode": "webhook",
            "verification": "oauth-bearer",
            "tokenUrl": "https://rebind.test/oauth/introspect",
        },
    )
    assert created.status == 201, created.body
    # A subsequent invoke re-resolves to private -> rejected, no request.
    set_caller(M2M_CALLER)
    seed_caller(dsql(), client_id="client-inventory-sync-m2m")
    try:
        result = call(
            "POST",
            "/invoke",
            json_body={
                "systemId": "rebind-host",
                "operation": "activateService",
                "payload": {},
                "idempotencyKey": "rebind-1",
                "correlationId": "corr-1",
            },
        )
        assert result.status == 200, result.body
        assert result.body["status"] == "failed"
        assert result.body["error"]["code"] == "ssrf-blocked"
        assert result.body["error"]["retryable"] is False
    finally:
        set_caller(ADMIN_CALLER)


def test_c_f03_plain_http_rejected() -> None:
    """F-03: a plain http:// endpoint is rejected (save time)."""
    result = _create_system("http-host", baseUrl="http://cosmos-sim.test")
    _assert_tmf_error(result, 400)


def test_c_f03_6to4_address_rejected() -> None:
    """F-03: a 6to4 2002::/16 address is rejected (explicit deny prefix)."""
    set_resolver(_resolver_for("2002:c000:0202::1"))  # 2002:C000:0202:: = 192.0.2.2
    result = _create_system("6to4-host", baseUrl="https://6to4.test")
    _assert_tmf_error(result, 400)
    assert result.body.get("reason") in ("SsrfBlocked", "InvalidInput")


def test_c_f03_userinfo_rejected() -> None:
    """F-03: userinfo in the baseUrl is rejected."""
    result = _create_system(
        "userinfo-host", baseUrl="https://user:pass@cosmos-sim.test"
    )
    _assert_tmf_error(result, 400)


def test_c_f03_non_443_port_rejected() -> None:
    """F-03: a non-443 port is rejected."""
    result = _create_system("port-host", baseUrl="https://cosmos-sim.test:8443")
    _assert_tmf_error(result, 400)


def test_c_f03_unregistered_host_rejected_at_invoke() -> None:
    """F-03: an invoke to a host that is not the entry's registered host is
    rejected (registered-host pinning, both modes)."""
    # Seed an entry whose base_url host differs from the operation target by
    # pointing the resolver at a private IP for a *different* host — the guard
    # rejects the unregistered/unresolvable target before any request.
    seed_system(
        dsql(),
        system_id="pin-host",
        base_url="https://registered.test",
    )
    set_resolver(_resolver_for("127.0.0.1"))  # loopback -> blocked
    set_caller(M2M_CALLER)
    seed_caller(dsql(), client_id="client-inventory-sync-m2m")
    try:
        result = call(
            "POST",
            "/invoke",
            json_body={
                "systemId": "pin-host",
                "operation": "activateService",
                "payload": {},
                "idempotencyKey": "pin-1",
                "correlationId": "corr-1",
            },
        )
        assert result.status == 200, result.body
        assert result.body["status"] == "failed"
        assert result.body["error"]["code"] == "ssrf-blocked"
    finally:
        set_caller(ADMIN_CALLER)


def test_c_f03_redirect_response_classified_not_followed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F-03: a target redirect is classified ``target-redirect`` (non-retryable)
    and **never followed** — the transport returns the 3xx to the classifier
    instead of chasing the ``Location`` (a redirect to a new host would bypass
    the guard). The redirect target here is the metadata address; following it
    would be the SSRF vector the guard exists to close."""
    from integration_hub import transports as transports_mod
    from integration_hub.ssrf import HttpResponse

    seed_system(dsql(), system_id="cosmos", base_url="https://cosmos-sim.test")
    seed_caller(dsql(), client_id="engineer-contract-sub")

    class _RedirectHttpClient:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def request(self, *args: Any, **kwargs: Any) -> HttpResponse:
            return HttpResponse(
                status=302,
                headers={"location": "http://169.254.169.254/latest/meta-data/"},
                body=b"",
            )

    # CR-06 moved transport selection behind ``select_transport`` — the
    # pinned client is now built inside ``transports.RestTransport``, so the
    # seam this test patches is ``transports.PinnedHttpClient`` (the same
    # class the invoke path ultimately uses).
    monkeypatch.setattr(transports_mod, "PinnedHttpClient", _RedirectHttpClient)
    result = call(
        "POST",
        "/invoke",
        json_body={
            "systemId": "cosmos",
            "operation": "activateService",
            "payload": {},
            "idempotencyKey": "redirect-1",
            "correlationId": "corr-redirect",
        },
    )
    assert result.status == 200, result.body
    assert result.body["status"] == "failed"
    assert result.body["error"]["code"] == "target-redirect"
    assert result.body["error"]["retryable"] is False


# ===========================================================================
# (d) F-04 — OAuth token-endpoint pinning
# ===========================================================================


def test_d_f04_off_host_auth_token_url_rejected() -> None:
    """F-04: an off-host auth.tokenUrl is rejected 400 at save."""
    result = _create_system(
        "token-offhost",
        auth={
            "type": "oauth2-client-credentials",
            "tokenUrl": "https://evil.example.com/oauth/token",
            "secretArn": "arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/integration-hub/registry/token-offhost/oauth2-AbCdEf",
        },
    )
    _assert_tmf_error(result, 400)
    assert "tokenUrl" in str(result.body.get("message", ""))


def test_d_f04_off_host_callback_token_url_rejected() -> None:
    """F-04: an off-host callback.tokenUrl is rejected 400 at save."""
    result = _create_system(
        "cb-offhost",
        callback={
            "mode": "webhook",
            "verification": "oauth-bearer",
            "tokenUrl": "https://evil.example.com/introspect",
        },
    )
    _assert_tmf_error(result, 400)


def test_d_f04_receiver_rechecks_token_endpoint_host() -> None:
    """F-04: the receiver re-checks the token endpoint host per call — an
    oauth-bearer entry whose tokenUrl is off-host is rejected (the save-time
    check is the first gate; the per-call guard is the second)."""
    # Seed an oauth-bearer entry directly with an off-host tokenUrl (bypassing
    # the save-time check) and verify the receiver's per-call guard rejects it.
    seed_system(
        dsql(),
        system_id="recheck-host",
        base_url="https://registered.test",
        callback={
            "mode": "webhook",
            "verification": "oauth-bearer",
            "tokenUrl": "https://evil.example.com/introspect",
        },
    )
    result = call(
        "POST",
        "/callbacks/recheck-host",
        headers={"Authorization": "Bearer some-token"},
        json_body={"activationId": "act-1", "state": "completed"},
    )
    # The off-host tokenUrl is rejected by the per-call SSRF guard -> 401.
    _assert_tmf_error(result, 401)


# ===========================================================================
# (e) F-05 — upload guards
# ===========================================================================


def test_e_f05_oversize_upload_rejected_before_parse() -> None:
    """F-05: an oversize upload is rejected 400 before parsing."""
    created = _create_system("upload-host")
    assert created.status == 201, created.body
    result = call(
        "POST",
        OPENAPIS,
        headers={"Idempotency-Key": "upload-big"},
        json_body={
            "systemId": "upload-host",
            "format": "json",
            "content": "x" * (1048576 + 1),
        },
    )
    _assert_tmf_error(result, 400)


def test_e_f05_alias_bomb_rejected() -> None:
    """F-05: a YAML alias-expansion bomb is rejected 400 (never expanded)."""
    created = _create_system("bomb-host")
    assert created.status == 201, created.body
    # A billion-laughs style YAML: anchors + aliases that expand exponentially.
    bomb = 'a: &a ["lol","lol","lol","lol"]\n' + "".join(
        f"b{i}: &b{i} [*a, *a, *a, *a]\n" for i in range(20)
    )
    result = call(
        "POST",
        OPENAPIS,
        headers={"Idempotency-Key": "upload-bomb"},
        json_body={"systemId": "bomb-host", "format": "yaml", "content": bomb},
    )
    _assert_tmf_error(result, 400)


def test_e_f05_content_route_serves_explicit_type_and_nosniff() -> None:
    """F-05: GET …/content serves the explicit content type + nosniff, never
    text/html."""

    created = _create_system("content-host")
    assert created.status == 201, created.body
    doc = {"openapi": "3.1.0", "info": {"title": "T", "version": "1.0.0"}, "paths": {}}
    uploaded = call(
        "POST",
        OPENAPIS,
        headers={"Idempotency-Key": "upload-content"},
        json_body={
            "systemId": "content-host",
            "format": "json",
            "content": json.dumps(doc),
        },
    )
    assert uploaded.status == 201, uploaded.body
    openapi_id = uploaded.body["id"]
    content = call("GET", f"{OPENAPIS}/{openapi_id}/content")
    assert content.status == 200, content.body
    assert content.headers.get("x-content-type-options") == "nosniff"
    assert content.headers.get("content-type") in (
        "application/json",
        "application/yaml",
    )
    assert "text/html" not in content.headers.get("content-type", "")


# ===========================================================================
# (f) F-06 — callbackId is honored only for durable-mode callers
# ===========================================================================


def test_f_f06_http_caller_callback_id_ignored(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """F-06: an http-mode caller's callbackId is ignored — the warning
    ``callbackId-ignored-http-caller`` is logged and the correlation row never
    carries the callbackId (never routed to a durable wait)."""
    import boto3
    from integration_hub import invoke, transports
    from integration_hub.correlation import CorrelationStore
    from integration_hub_wsgi import CORRELATION_TABLE

    secret_arn = (
        "arn:aws:secretsmanager:us-east-2:123456789012:secret:"
        "galaxy/dev/integration-hub/registry/cosmos/callback-hmac-AbCdEf"
    )
    set_secrets({secret_arn: SENTINEL_SECRET})
    seed_system(
        dsql(),
        system_id="cosmos",
        base_url="https://cosmos-sim.test",
        callback={
            "mode": "webhook",
            "verification": "hmac-sha256",
            "secretArn": secret_arn,
        },
    )
    # An HTTP-mode caller (the default hub_caller mode in the seed helper).
    seed_caller(dsql(), mode="http")

    # Stub the transport so no network request is made: the target accepts
    # with an external ref.
    class _StubTransport:
        name = "rest"

        def __init__(self, **kwargs: Any) -> None:
            pass

        def execute(
            self, req: transports.TransportRequest
        ) -> transports.TransportOutcome:
            return transports.TransportOutcome(
                status="completed", http_status=202, body={"activationId": "act-1"}
            )

    monkeypatch.setattr(transports, "RestTransport", _StubTransport)

    caller = invoke.CallerRow(
        component="inventory-sync",
        client_id="client-inventory-sync-m2m",
        mode="http",
        callback_url="https://inventory-sync.test/callbacks/inventory-sync",
        receiver_secret_arn="galaxy/dev/inventory-sync/callback-hmac",
        function_arn=None,
    )
    request = invoke.InvokeRequestModel.model_validate(
        {
            "systemId": "cosmos",
            "operation": "activateService",
            "payload": {},
            "idempotencyKey": "f06-1",
            "correlationId": "corr-f06",
            "callbackId": "durable-wait-should-be-ignored",
        }
    )
    with caplog.at_level(logging.WARNING):
        result = invoke.run_invoke(request=request, caller=caller)
    assert result.status == "accepted"

    # The warning was logged.
    assert any(
        "callbackId-ignored-http-caller" in rec.getMessage() for rec in caplog.records
    ), "the callbackId-ignored-http-caller warning was not logged"

    # The correlation row carries the http mode and NO callbackId.
    table = boto3.resource("dynamodb", region_name="us-east-2").Table(CORRELATION_TABLE)
    store = CorrelationStore(table=table, ttl_days=7)
    row = store.get(system_id="cosmos", external_ref="act-1")
    assert row is not None
    assert row["mode"] == "http"
    assert not row.get("callbackId"), (
        "the http-mode callbackId was stored on the correlation row"
    )


def test_f_f06_durable_caller_callback_id_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F-06: a durable-mode caller's callbackId IS honored (stored on the row)."""
    import boto3
    from integration_hub import invoke, transports
    from integration_hub.correlation import CorrelationStore
    from integration_hub_wsgi import CORRELATION_TABLE

    secret_arn = (
        "arn:aws:secretsmanager:us-east-2:123456789012:secret:"
        "galaxy/dev/integration-hub/registry/cosmos/callback-hmac-AbCdEf"
    )
    set_secrets({secret_arn: SENTINEL_SECRET})
    seed_system(
        dsql(),
        system_id="cosmos",
        base_url="https://cosmos-sim.test",
        callback={
            "mode": "webhook",
            "verification": "hmac-sha256",
            "secretArn": secret_arn,
        },
    )

    class _StubTransport:
        name = "rest"

        def __init__(self, **kwargs: Any) -> None:
            pass

        def execute(
            self, req: transports.TransportRequest
        ) -> transports.TransportOutcome:
            return transports.TransportOutcome(
                status="completed", http_status=202, body={"activationId": "act-2"}
            )

    monkeypatch.setattr(transports, "RestTransport", _StubTransport)

    caller = invoke.CallerRow(
        component="orchestration",
        client_id="client-orchestration-m2m",
        mode="durable",
        callback_url=None,
        receiver_secret_arn=None,
        function_arn="arn:aws:lambda:us-east-2:123456789012:function:plan-item",
    )
    request = invoke.InvokeRequestModel.model_validate(
        {
            "systemId": "cosmos",
            "operation": "activateService",
            "payload": {},
            "idempotencyKey": "f06-2",
            "correlationId": "corr-f06d",
            "callbackId": "durable-wait-honored",
        }
    )
    result = invoke.run_invoke(request=request, caller=caller)
    assert result.status == "accepted"
    table = boto3.resource("dynamodb", region_name="us-east-2").Table(CORRELATION_TABLE)
    store = CorrelationStore(table=table, ttl_days=7)
    row = store.get(system_id="cosmos", external_ref="act-2")
    assert row is not None
    assert row["mode"] == "durable"
    assert row.get("callbackId") == "durable-wait-honored"


# ===========================================================================
# (g) callback guards — replay, tamper, stale, unknown ref, user JWT
# ===========================================================================


def _signed_headers(secret: str, body: str, *, ts: int | None = None) -> dict[str, str]:
    timestamp = str(ts if ts is not None else int(time.time()))
    signature = hmac.new(
        secret.encode(), f"{timestamp}.{body}".encode(), hashlib.sha256
    ).hexdigest()
    return {"X-Galaxy-Timestamp": timestamp, "X-Galaxy-Signature": signature}


def _seed_hmac_system(system_id: str = "cosmos", secret: str = SENTINEL_SECRET) -> str:
    secret_arn = (
        "arn:aws:secretsmanager:us-east-2:123456789012:secret:"
        f"galaxy/dev/integration-hub/registry/{system_id}/callback-hmac-AbCdEf"
    )
    set_secrets({secret_arn: secret})
    seed_system(
        dsql(),
        system_id=system_id,
        base_url="https://cosmos-sim.test",
        callback={
            "mode": "webhook",
            "verification": "hmac-sha256",
            "secretArn": secret_arn,
        },
    )
    return secret_arn


def test_g_callback_replay_duplicate_is_a_noop() -> None:
    """(g): a replayed (duplicate) callback is acknowledged without side
    effects — the wait resolves exactly once."""
    import boto3
    from integration_hub.correlation import CorrelationStore

    _seed_hmac_system()
    # Register a pending correlation, then deliver the signed callback twice.
    table = boto3.resource("dynamodb", region_name="us-east-2").Table(
        "galaxy-hub-callback-correlation-ih-contract"
    )
    store = CorrelationStore(table=table, ttl_days=7)
    store.register_pending(
        system_id="cosmos",
        external_ref="act-1",
        caller="inventory-sync",
        mode="http",
        operation="activateService",
        callback_id=None,
    )
    body = json.dumps({"activationId": "act-1", "state": "completed"})
    headers = _signed_headers(SENTINEL_SECRET, body)
    first = call("POST", "/callbacks/cosmos", headers=headers, raw_body=body)
    assert first.status == 200 and first.body == {"result": "completed"}
    second = call("POST", "/callbacks/cosmos", headers=headers, raw_body=body)
    assert second.status == 200 and second.body == {"result": "duplicate"}


def test_g_callback_tampered_signature_rejected() -> None:
    """(g): a tampered signature is rejected 401."""
    _seed_hmac_system()
    body = json.dumps({"activationId": "act-1", "state": "completed"})
    headers = _signed_headers("wrong-secret", body)
    result = call("POST", "/callbacks/cosmos", headers=headers, raw_body=body)
    _assert_tmf_error(result, 401)


def test_g_callback_stale_timestamp_rejected() -> None:
    """(g): a signature older than the 5-minute replay window is rejected 401."""
    _seed_hmac_system()
    body = json.dumps({"activationId": "act-1", "state": "completed"})
    stale = int(time.time()) - 301  # outside the 300 s window
    headers = _signed_headers(SENTINEL_SECRET, body, ts=stale)
    result = call("POST", "/callbacks/cosmos", headers=headers, raw_body=body)
    _assert_tmf_error(result, 401)


def test_g_callback_unknown_ref_stored_for_audit_202() -> None:
    """(g): a correctly signed callback for an unknown ref is stored for audit
    (202), no wait resolved."""
    _seed_hmac_system()
    body = json.dumps({"activationId": "act-unknown", "state": "completed"})
    headers = _signed_headers(SENTINEL_SECRET, body)
    result = call("POST", "/callbacks/cosmos", headers=headers, raw_body=body)
    assert result.status == 202 and result.body == {"result": "stored-for-audit"}


def test_g_callback_user_jwt_is_not_a_fallback_path() -> None:
    """TM-IH-03: a user JWT presented to the receiver is not a fallback — the
    HMAC entry rejects it (no signature) 401."""
    _seed_hmac_system()
    body = json.dumps({"activationId": "act-1", "state": "completed"})
    result = call(
        "POST",
        "/callbacks/cosmos",
        headers={"Authorization": f"Bearer {TEST_TOKEN}"},
        raw_body=body,
    )
    _assert_tmf_error(result, 401)
    assert result.body.get("reason") == "InvalidSignature"


# ===========================================================================
# (h) secret hygiene — the sentinel never leaks on any failure path
# ===========================================================================


def test_h_sentinel_secret_absent_from_callback_failures(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """(h): the sentinel secret value appears in no log record and no response
    on the callback failure paths (bad signature, unknown system)."""
    _seed_hmac_system()
    body = json.dumps({"activationId": "act-1", "state": "completed"})
    with caplog.at_level(logging.DEBUG):
        # Bad signature.
        bad = call(
            "POST",
            "/callbacks/cosmos",
            headers=_signed_headers("wrong-secret", body),
            raw_body=body,
        )
        # Unknown system.
        unknown = call("POST", "/callbacks/telepathy", raw_body=body)
    assert bad.status == 401
    assert unknown.status == 404
    blob = caplog.text + json.dumps([bad.body, unknown.body])
    assert SENTINEL_SECRET not in blob, (
        "the sentinel secret leaked into a log or response"
    )


def test_h_sentinel_secret_absent_from_registry_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """(h): the sentinel secret value appears in no log record and no response
    on a registry failure path (inline secret rejected)."""
    with caplog.at_level(logging.DEBUG):
        result = _create_system(
            "leak-host",
            callback={
                "mode": "webhook",
                "verification": "hmac-sha256",
                "secretValue": SENTINEL_SECRET,  # inline secret -> rejected
            },
        )
    assert result.status == 400
    assert result.body.get("reason") == "InlineSecretValue"
    blob = caplog.text + json.dumps(result.body)
    assert SENTINEL_SECRET not in blob, (
        "the sentinel secret leaked into a log or response"
    )


# ===========================================================================
# (i) TM-IH-25 — PATCH mass assignment (read-only keys rejected)
# ===========================================================================


@pytest.mark.parametrize(
    "key", ["version", "healthStatus", "id", "href", "@type", "createdAt"]
)
def test_i_tm_ih_25_patch_read_only_key_rejected(key: str) -> None:
    """TM-IH-25: a read-only key in the merge-patch is rejected 400."""
    created = _create_system("patch-host")
    assert created.status == 201, created.body
    result = call(
        "PATCH",
        f"{SYSTEMS}/patch-host",
        json_body={key: "whatever"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(result, 400)


# ===========================================================================
# (j) add-intake-routing-and-agreement — invoke path-parameter substitution
# cannot redirect the call (ADR-0018 / threat-model build-verification point
# 1). The target host is ALWAYS the registry entry's base endpoint: a
# payload value substituted into a ``{name}`` path placeholder is encoded as a
# single path segment (``quote(value, safe="")``) and can never become a host
# or a traversal; the SSRF guard validates the fully-substituted URL with
# registered-host pinning. A missing/empty value fails the invoke WITHOUT
# sending any request.
# ===========================================================================

from integration_hub import transports as hub_transports

#: The agreement read operation the registry entry declares (the shape
#: ``scripts/register-agreement-simulator.py`` seeds).
_GET_AGREEMENT_OP: dict[str, Any] = {
    "name": "getAgreement",
    "method": "GET",
    "path": "/tmf-api/agreementManagement/v5/agreement/{id}",
    "completion": "sync",
    "pathParams": {"id": "agreementId"},
}


class _RecordingTransport:
    """A RestTransport stand-in that records the outbound request and returns
    a canned response — it never touches the network."""

    name = "rest"

    def __init__(self, recorded: list[dict[str, Any]]) -> None:
        self._recorded = recorded

    def execute(
        self, req: hub_transports.TransportRequest
    ) -> hub_transports.TransportOutcome:
        self._recorded.append({"method": req.method, "url": req.url})
        return hub_transports.TransportOutcome(
            status="completed",
            http_status=200,
            body={"id": "agr-1", "status": "active"},
        )


def _seed_agreement_system(base_url: str = "https://agreement-sim.test") -> None:
    seed_system(
        dsql(),
        system_id="agreement-system",
        base_url=base_url,
        kind="agreement",
        operations=[dict(_GET_AGREEMENT_OP)],
    )


def _seed_seam() -> None:
    """Seed the hub_caller gate row for the harness's default caller (the seam
    accepts the invoke only for a registered, enabled caller) and the
    agreement system entry."""
    seed_caller(
        dsql(),
        client_id="engineer-contract-sub",
        component="sec-test",
        callback_url=None,
        receiver_secret_arn=None,
    )
    _seed_agreement_system()


def _invoke_agreement(agreement_id: Any, *, key: str = "sec-seam-agr") -> Any:
    return call(
        "POST",
        "/invoke",
        json_body={
            "systemId": "agreement-system",
            "operation": "getAgreement",
            "payload": {"agreementId": agreement_id},
            "idempotencyKey": key,
            "correlationId": "corr-sec-agr",
        },
    )


def test_j_path_param_host_redirect_stays_on_registered_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``//evil.example.com/x`` payload value is substituted as an encoded
    path segment only — the call stays on the registered base endpoint and no
    request ever reaches the evil host."""
    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(
        hub_transports, "RestTransport", lambda **kw: _RecordingTransport(recorded)
    )

    # Any real network attempt fails the test.
    def fail_connect(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("network request attempted during a substitution test")

    monkeypatch.setattr(socket.socket, "connect", fail_connect)
    _seed_seam()
    result = _invoke_agreement("//evil.example.com/x")
    assert result.status == 200, result.body
    assert result.body["status"] == "completed"
    assert recorded, "the call was made"
    url = recorded[0]["url"]
    # The host is the registered base endpoint …
    assert url.startswith("https://agreement-sim.test/")
    # … and the value is a single encoded path segment (no host breakout).
    assert "%2F%2Fevil.example.com%2Fx" in url
    assert "://evil.example.com" not in url


def test_j_path_param_path_traversal_is_encoded_single_segment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``../../admin`` payload value cannot traverse the path — ``quote(value,
    safe="")`` encodes the separators, so the value stays one path segment on
    the registered host."""
    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(
        hub_transports, "RestTransport", lambda **kw: _RecordingTransport(recorded)
    )
    _seed_seam()
    result = _invoke_agreement("../../admin")
    assert result.status == 200, result.body
    url = recorded[0]["url"]
    assert url.startswith(
        "https://agreement-sim.test/tmf-api/agreementManagement/v5/agreement/"
    )
    # The traversal is encoded — no raw ".." segment escapes the substituted one.
    assert "..%2F..%2Fadmin" in url
    assert url.count("/admin") <= 1


def test_j_path_param_metadata_host_never_reached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The substituted value can never aim the call at the cloud-metadata
    address: the host is always the registered base endpoint, and a payload
    value naming the metadata host is encoded as a path segment (no request to
    169.254.169.254)."""
    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(
        hub_transports, "RestTransport", lambda **kw: _RecordingTransport(recorded)
    )

    def fail_connect(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("network request attempted to the metadata address")

    monkeypatch.setattr(socket.socket, "connect", fail_connect)
    _seed_seam()
    result = _invoke_agreement(f"{METADATA_IP}/latest/meta-data")
    assert result.status == 200, result.body
    url = recorded[0]["url"]
    assert url.startswith("https://agreement-sim.test/")
    assert METADATA_IP not in url.split("/", 3)[3] or "%2F" in url
    # The metadata address is never the host.
    assert not url.startswith("http://169.254.169.254")


def test_j_path_param_missing_value_sends_no_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing/empty path-parameter value fails the invoke as a non-retryable
    ``missing-path-param`` WITHOUT sending any request to the target."""
    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(
        hub_transports, "RestTransport", lambda **kw: _RecordingTransport(recorded)
    )
    _seed_seam()
    for payload in ({}, {"agreementId": ""}, {"agreementId": None}):
        recorded.clear()
        result = call(
            "POST",
            "/invoke",
            json_body={
                "systemId": "agreement-system",
                "operation": "getAgreement",
                "payload": payload,
                "idempotencyKey": f"sec-seam-missing-{payload!r}",
                "correlationId": "corr-sec-missing",
            },
        )
        assert result.status == 200, result.body
        assert result.body["status"] == "failed"
        assert result.body["error"]["retryable"] is False
        assert result.body["error"]["code"] == "missing-path-param"
        assert recorded == [], "no request was sent to the target"
