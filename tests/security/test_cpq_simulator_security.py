"""CPQ simulator security tests (task 7.4 of add-cpq-simulator).

Threat-model mitigations verified end to end through the **real** router and
handlers (the ``cpq_simulator_wsgi`` contract harness), not just at the unit
level:

* **(a) TM-CPQ-01 / T-4 — the SSRF guard on the admin-configurable target.**
  ``PUT /config`` rejects every blocked range (private, loopback, link-local,
  metadata, unique-local IPv6) with a TMF 400 and keeps the previous config; a
  public host is accepted; a resolution failure **fails closed** (the URL is
  rejected, never passed through).
* **(b) TM-CPQ-01 — redirects are never followed on the target call.** A 3xx
  target response surfaces as the response; the M2M-bearing POST is not
  redirected to another host (the redirect target is never reached).
* **(c) T-6 / TM-CPQ-01 — the M2M secret and token never leak.** On every
  submission failure path the sentinel token (and, on the exchange path, the
  sentinel client secret) appear in no log record, submission record, response
  body or exception message.
* **(d) T-7 — mass assignment.** The server-managed ``submissionCounter`` and
  any key outside a closed payload's allow-list are rejected with a TMF 400
  **naming the key**, and nothing is changed.
* **(e) TM-CPQ-03 / board m-0174 — hostile identity values.** A
  ``relatedOrderId`` / ``externalId`` / ``idempotencyKey`` that could alter a
  serialized document (quotes, braces, nested JSON) is rejected at the boundary
  with a TMF 400; a recorded request stays a valid TMF622 instance (structural
  substitution, never string substitution on serialized JSON).

(req: threat-model T-4/T-6/T-7/TM-CPQ-01/TM-CPQ-03; AGENTS.md §8.6.)
"""

from __future__ import annotations

import http
import http.server
import json
import logging
import socket
import sys
import threading
from pathlib import Path
from typing import Any, ClassVar

import pytest

ROOT = Path(__file__).resolve().parents[2]

# Make the contract harness (and the simulator it drives) importable. The
# harness installs the admin-caller injection and the DNS fake at import.
sys.path.insert(0, str(ROOT / "tests" / "contract"))
sys.path.insert(0, str(ROOT / "simulators" / "cpq" / "src"))

import cpq_simulator_wsgi as harness
from cpq_simulator import deps
from cpq_simulator.router import handler
from cpq_simulator.target_client import TargetCallError, TargetClient, TargetResponse
from cpq_simulator.url_guard import validate_target_url
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError

BASE = "/_sim/cpq"

#: The sentinel M2M token: it must never appear in a log, submission record,
#: response body or exception message on any failure path.
SENTINEL_TOKEN = "SENTINEL-M2M-TOKEN-DO-NOT-LEAK-9f86d081884c7d65"
#: The sentinel M2M client secret (Secrets Manager): same guarantee.
SENTINEL_SECRET = "SENTINEL-CLIENT-SECRET-DO-NOT-LEAK-1a2b3c4d5e6f"


def _clear_idempotency_table() -> None:
    """Empty the moto-backed idempotency table between tests.

    Uses the harness's table name: the ``IdempotencyGateway`` caches its
    persistence layer (and the table name) on first use, so this module must
    share the contract module's idempotency table name — a different name would
    make the cached layer look for a table absent from the current moto context.
    """
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    table = harness.IDEMPOTENCY_TABLE
    desc = client.describe_table(TableName=table)["Table"]
    key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
    start_key: dict | None = None
    while True:
        resp = client.scan(
            TableName=table,
            **({"ExclusiveStartKey": start_key} if start_key else {}),
        )
        for item in resp.get("Items", []):
            client.delete_item(TableName=table, Key={a: item[a] for a in key_attrs})
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break


@pytest.fixture(scope="module", autouse=True)
def _moto_tables() -> Any:
    """Moto-backed run-state + idempotency tables for the whole module.

    Creates the **harness's default** table names (shared with the contract
    module) under this module's moto context. The idempotency table name must
    match the contract module's: the ``IdempotencyGateway`` caches its
    persistence layer (and the table name) on first use, so a divergent name
    here would make the cached layer look for a table absent from this context.
    """
    import boto3
    from moto import mock_aws

    with harness.idempotency_table_env(), harness.admin_caller(), mock_aws():
        dynamodb = boto3.resource("dynamodb", region_name="us-east-2")
        dynamodb.create_table(
            TableName=harness.STATE_TABLE,
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
                {"AttributeName": "entity", "AttributeType": "S"},
                {"AttributeName": "created_at", "AttributeType": "N"},
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "gsi1",
                    "KeySchema": [
                        {"AttributeName": "entity", "KeyType": "HASH"},
                        {"AttributeName": "created_at", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        dynamodb.create_table(
            TableName=harness.IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        harness.reset_harness()
        yield


@pytest.fixture(autouse=True)
def _fresh_state() -> Any:
    """A clean seeded run state and an empty idempotency table per test."""
    harness.reset_harness()
    _clear_idempotency_table()
    yield


def _call(
    method: str,
    path: str,
    body: Any = None,
    *,
    query: str = "",
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    """Drive the real router (admin caller injected by the harness)."""
    all_headers = {
        "Authorization": "Bearer security-test-token",
        "Content-Type": "application/json",
        **(headers or {}),
    }
    event = make_api_event(
        method=method,
        path=f"{BASE}{path}",
        headers=all_headers,
        body=body,
        query_string=query,
    )
    result = handler(event, None)
    payload = json.loads(result["body"]) if result.get("body") else None
    return int(result["statusCode"]), payload


# ===========================================================================
# (a) TM-CPQ-01 / T-4 — the SSRF guard on the admin-configurable target
# ===========================================================================

#: Every blocked range (design §8), as an IP literal (no resolution needed).
_BLOCKED_IP_LITERALS = [
    "https://127.0.0.1/target",  # loopback
    "https://10.0.0.5/target",  # private 10/8
    "https://172.16.0.9/target",  # private 172.16/12
    "https://192.168.1.1/target",  # private 192.168/16
    "https://169.254.169.254/latest/meta-data/",  # link-local + metadata
    "https://[::1]/target",  # IPv6 loopback
    "https://[fd00::1]/target",  # IPv6 unique-local
    "https://[fe80::1]/target",  # IPv6 link-local
]


@pytest.mark.parametrize("url", _BLOCKED_IP_LITERALS)
def test_a_ssrf_guard_rejects_every_blocked_range_at_config_write(url: str) -> None:
    """(a) A blocked target URL is rejected 400 and the previous config stays."""
    status, before = _call("GET", "/config")
    assert status == 200
    status, body = _call("PUT", "/config", {"targetUrl": url})
    assert status == 400, f"{url} must be rejected"
    assert body["reason"] == "InvalidInput"
    # The previous config remains in effect (targetUrl unchanged).
    _, after = _call("GET", "/config")
    assert after.get("targetUrl") == before.get("targetUrl")


def test_a_ssrf_guard_accepts_a_public_host() -> None:
    """(a) A public https host is accepted (no legitimate target is blocked)."""
    status, body = _call(
        "PUT", "/config", {"targetUrl": "https://order-intake.example.com"}
    )
    assert status == 200
    assert body["targetUrl"] == "https://order-intake.example.com"


def test_a_ssrf_guard_rejects_a_host_resolving_to_a_private_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(a) A hostname that resolves into a blocked range is rejected."""
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **k: [(2, 1, 6, "", ("10.0.0.7", port or 443))],
    )
    status, body = _call(
        "PUT", "/config", {"targetUrl": "https://internal.example.com"}
    )
    assert status == 400
    assert body["reason"] == "InvalidInput"


def test_a_ssrf_guard_fails_closed_on_resolution_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(a) A hostname that cannot be resolved is rejected — never passed through."""

    def _fail(host: str, port: Any, *a: Any, **k: Any) -> Any:
        raise socket.gaierror("resolution failed")

    monkeypatch.setattr(socket, "getaddrinfo", _fail)
    status, body = _call(
        "PUT", "/config", {"targetUrl": "https://unresolvable.example.com"}
    )
    assert status == 400
    assert body["reason"] == "InvalidInput"


def test_a_url_guard_unit_blocked_ranges_and_public_host() -> None:
    """(a) ``validate_target_url`` directly: blocked ranges, public host, fail closed."""
    # Blocked IP literals raise.
    for url in _BLOCKED_IP_LITERALS:
        with pytest.raises(TmfApiError):
            validate_target_url(url)
    # A public host resolves to a public address → accepted.
    validate_target_url(
        "https://order-intake.example.com",
        resolver=lambda host, port: [(2, 1, 6, "", ("93.184.216.34", port or 443))],
    )

    # A resolution failure fails closed.
    def _fail(host: str, port: Any) -> Any:
        raise socket.gaierror("nope")

    with pytest.raises(TmfApiError):
        validate_target_url("https://unresolvable.example.com", resolver=_fail)
    # Non-https is rejected.
    with pytest.raises(TmfApiError):
        validate_target_url("http://order-intake.example.com")


# ===========================================================================
# (b) TM-CPQ-01 — redirects are never followed on the target call
# ===========================================================================


class _RedirectServer(http.server.BaseHTTPRequestHandler):
    requests: ClassVar[list[str]] = []

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        _RedirectServer.requests.append(self.path)
        if self.path.startswith("/redirect"):
            self.send_response(302)
            self.send_header("Location", "/evil")
            self.end_headers()
            self.wfile.write(b'{"moved": true}')
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"evil": true}')

    def log_message(self, format: str, *args: Any) -> None:  # silence the server
        return


@pytest.fixture
def redirect_server() -> Any:
    _RedirectServer.requests = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RedirectServer)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    thread.join(timeout=5)


def test_b_redirects_are_never_followed(
    redirect_server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(b) A 3xx target response is not followed — the M2M-bearing POST cannot
    be redirected to another host (the redirect target is never reached)."""
    # The local server is plain http on loopback; the guard is exercised by its
    # own tests above, so stub it for this transport-level check.
    from cpq_simulator import target_client

    monkeypatch.setattr(target_client, "validate_target_url", lambda url, **kw: None)

    # The harness fakes getaddrinfo to resolve every host to a public address,
    # which would rewrite this test's local 127.0.0.1 server to an unreachable
    # public IP. Pass IP literals through unchanged (this test connects only to
    # the loopback literal).
    def _ip_literal_resolver(host: str, port: Any, *args: Any, **kwargs: Any) -> Any:
        return [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                (host, port or 0),
            )
        ]

    monkeypatch.setattr(socket, "getaddrinfo", _ip_literal_resolver)
    client = TargetClient(token_provider=lambda: SENTINEL_TOKEN)
    response = client.post_product_order(
        f"{redirect_server}/redirect",
        body={"@type": "ProductOrder"},
        external_id="ext-1",
        idempotency_key="key-1",
        correlation_id="corr-1",
        timeout_s=5,
    )
    # The 3xx surfaces as the response — it is NOT followed.
    assert response.status == 302
    # Only the original request hit the server; /evil was never reached.
    paths = _RedirectServer.requests
    assert any(path.startswith("/redirect") for path in paths)
    assert not any(path.startswith("/evil") for path in paths), (
        "the redirect target was contacted — the M2M-bearing POST was redirected"
    )


# ===========================================================================
# (c) T-6 / TM-CPQ-01 — the M2M secret and token never leak
# ===========================================================================


class _FailingTarget:
    """A target client whose every call fails (timeout / connection error)."""

    def __init__(self) -> None:
        self.calls = 0

    def post_product_order(self, base_url: str, **kwargs: Any) -> TargetResponse:
        self.calls += 1
        raise TargetCallError("target call failed: TimeoutError")

    def post_cancel_product_order(self, base_url: str, **kwargs: Any) -> TargetResponse:
        self.calls += 1
        raise TargetCallError("target call failed: TimeoutError")


def test_c_sentinel_token_never_leaks_on_a_submission_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """(c) On a submission whose target calls all fail, the sentinel token
    appears in no log record, submission record, response body or exception
    message (T-6)."""
    caplog.set_level(logging.DEBUG)
    deps.set_token_provider(lambda: SENTINEL_TOKEN)
    deps.set_target_client(_FailingTarget())
    deps.set_sleep(lambda _s: None)

    status, record = _call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "sec-leak-1"}
    )
    assert status == 201  # 201 with the record regardless of the verdict
    assert record["status"] == "failed"

    # The sentinel is absent from the response body and every recorded leg.
    blobs = {
        "the response body": json.dumps(record),
        "the captured logs": caplog.text,
    }
    # The submission record as stored (GET /submissions).
    _, listed = _call("GET", "/submissions")
    blobs["the submission collection"] = json.dumps(listed)
    for where, blob in blobs.items():
        assert SENTINEL_TOKEN not in blob, f"the sentinel token leaked into {where}"
    for rec in caplog.records:
        assert SENTINEL_TOKEN not in rec.getMessage(), (
            "the token leaked into a log record"
        )
        assert SENTINEL_TOKEN not in repr(rec.__dict__), (
            "the token leaked into a log record dict"
        )


def test_c_sentinel_secret_never_leaks_on_a_token_exchange_failure(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(c) On the M2M token-exchange failure path the sentinel client secret
    appears in no log record or exception message (T-6)."""
    caplog.set_level(logging.DEBUG)
    from cpq_simulator import m2m

    class _FakeSecrets:
        def get_secret_value(self, SecretId: str) -> dict[str, Any]:
            return {"SecretString": SENTINEL_SECRET}

    monkeypatch.setenv("GALAXY_CPQ_M2M_CLIENT_ID", "client-cpq-m2m")
    monkeypatch.setenv("GALAXY_AUTH_TOKEN_ENDPOINT", "https://token.example.com/token")
    deps.set_secrets(_FakeSecrets())
    m2m.reset_token_cache()

    # Make the token endpoint fail (connection refused) — the exchange raises.
    def _fail_urlopen(request: Any, timeout: Any = None) -> Any:
        raise OSError("connection refused")

    monkeypatch.setattr("urllib.request.urlopen", _fail_urlopen)

    with pytest.raises(RuntimeError) as excinfo:
        m2m.get_token()
    # The exception message names only the exception type — never the request
    # (which carries the secret).
    assert SENTINEL_SECRET not in str(excinfo.value)
    assert SENTINEL_SECRET not in caplog.text
    for rec in caplog.records:
        assert SENTINEL_SECRET not in rec.getMessage()


# ===========================================================================
# (d) T-7 — mass assignment
# ===========================================================================


def test_d_submission_counter_is_rejected_naming_the_key() -> None:
    """(d) The server-managed ``submissionCounter`` is rejected 400 naming it."""
    status, body = _call("PUT", "/config", {"submissionCounter": 99})
    assert status == 400
    assert body["reason"] == "InvalidInput"
    assert "submissionCounter" in body["message"]


def test_d_unknown_config_key_is_rejected_naming_the_key() -> None:
    """(d) A key outside the closed config payload is rejected 400 naming it."""
    status, body = _call("PUT", "/config", {"evilKey": "x"})
    assert status == 400
    assert body["reason"] == "InvalidInput"
    assert "evilKey" in body["message"]


def test_d_unknown_submission_create_key_is_rejected() -> None:
    """(d) A key outside the closed ``SubmissionCreate`` payload is rejected."""
    status, body = _call(
        "POST",
        "/submissions",
        {"evilKey": "x"},
        headers={"Idempotency-Key": "sec-ma-1"},
    )
    assert status == 400
    assert body["reason"] == "InvalidInput"
    assert "evilKey" in body["message"]


def test_d_unknown_scenario_selection_key_is_rejected() -> None:
    """(d) A key outside the closed ``ScenarioSelection`` payload is rejected."""
    status, body = _call("PUT", "/scenario", {"scenario": "happy", "evilKey": "x"})
    assert status == 400
    assert body["reason"] == "InvalidInput"
    assert "evilKey" in body["message"]


def test_d_rejected_mass_assignment_changes_nothing() -> None:
    """(d) A rejected mass-assignment write leaves the config unchanged."""
    _, before = _call("GET", "/config")
    _call("PUT", "/config", {"submissionCounter": 99, "failureRate": 150})
    _, after = _call("GET", "/config")
    assert after.get("submissionCounter") == before.get("submissionCounter")
    assert after.get("failureRate") == before.get("failureRate")


# ===========================================================================
# (e) TM-CPQ-03 / board m-0174 — hostile identity values
# ===========================================================================

#: Values that could alter a serialized document if substituted as text.
_HOSTILE_VALUES = [
    '"}',  # close a string and inject JSON
    '{"injected": true}',  # a nested JSON object
    'a"b',  # an embedded quote
    "x' OR '1'='1",  # an injection-shaped string
    "<script>alert(1)</script>",  # markup
]


@pytest.mark.parametrize("field", ["externalId", "idempotencyKey", "relatedOrderId"])
@pytest.mark.parametrize("value", _HOSTILE_VALUES)
def test_e_hostile_identity_values_are_rejected_at_the_boundary(
    field: str, value: str
) -> None:
    """(e) A hostile ``externalId`` / ``idempotencyKey`` / ``relatedOrderId`` is
    rejected 400 at the boundary — before it reaches the order builder."""
    status, body = _call(
        "POST",
        "/submissions",
        {field: value},
        headers={"Idempotency-Key": "sec-hostile-1"},
    )
    assert status == 400, f"{field}={value!r} must be rejected"
    assert body["reason"] == "InvalidInput"
    # The rejected value is never echoed into the error message (it is untrusted
    # input). Checked against the ``message`` field specifically — a whole-body
    # substring check is meaningless for values that are JSON-syntax fragments
    # (e.g. ``"}`` occurs in every serialized object's closing).
    assert value not in body.get("message", ""), (
        f"the rejected {field} value was echoed into the error message"
    )


def test_e_recorded_request_stays_a_valid_tmf622_instance() -> None:
    """(e) A recorded submission's request is a valid TMF622 ``ProductOrder`` —
    structural substitution never lets an identity value alter the document
    structure (the builder substitutes inside the parsed object tree)."""
    status, record = _call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "sec-struct-1"}
    )
    assert status == 201
    request = record["request"]
    assert request["@type"] == "ProductOrder"
    # The externalId entry carries the resolved identity verbatim (no structure
    # injected), and the document is still a well-formed ProductOrder.
    assert request["externalId"][0]["id"] == record["externalId"]
    assert isinstance(request["productOrderItem"], list)
    assert all(
        item["action"] in {"add", "modify", "delete", "noChange"}
        for item in request["productOrderItem"]
    )


# ===========================================================================
# (f) add-intake-routing-and-agreement — D15 / build-verification point 5:
# the TMF651 agreement **read** surface (``X-Api-Key``) and the control API
# (admin JWT) are enforced **independently** on the shared Lambda. Neither
# surface falls through to the other's auth: the read surface never accepts a
# bare JWT (it needs the API key), and the control API never accepts a bare
# API key (it needs the admin JWT). The API key itself is read from Secrets
# Manager at run time and never appears in a response, log or error body.
# ===========================================================================

from cpq_simulator_wsgi import AGREEMENT_API_KEY, AGREEMENT_BASE


def _read_surface_call(
    path: str, *, api_key: str | None = AGREEMENT_API_KEY, bearer: str | None = None
) -> tuple[int, Any]:
    """Drive the TMF651 agreement read surface (no bearer unless given)."""
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if api_key is not None:
        headers["X-Api-Key"] = api_key
    if bearer is not None:
        headers["Authorization"] = f"Bearer {bearer}"
    event = make_api_event(
        method="GET", path=f"{AGREEMENT_BASE}{path}", headers=headers
    )
    result = handler(event, None)
    payload = json.loads(result["body"]) if result.get("body") else None
    return int(result["statusCode"]), payload


def test_f_agreement_read_surface_requires_api_key() -> None:
    """The read surface rejects a missing or invalid ``X-Api-Key`` with a TMF
    401 — a bare (or absent) JWT does not grant read access."""
    # No API key, no bearer → 401.
    status, body = _read_surface_call("/agreement/agr-1", api_key=None)
    assert status == 401
    assert body.get("reason"), "the 401 carries a TMF-shaped Error body"
    # A wrong API key → 401.
    status, _body = _read_surface_call("/agreement/agr-1", api_key="wrong-key")
    assert status == 401
    # A valid bearer but no API key → still 401 (no JWT fall-through).
    status, _body = _read_surface_call(
        "/agreement/agr-1", api_key=None, bearer="some-jwt"
    )
    assert status == 401


def test_f_agreement_read_surface_accepts_api_key_without_jwt() -> None:
    """The read surface accepts a valid ``X-Api-Key`` with no bearer at all —
    the registry entry authenticates with the API key, not the admin JWT."""
    status, agreement = _read_surface_call("/agreement/agr-1")
    assert status == 200
    assert agreement["id"] == "agr-1"


def test_f_control_api_rejects_api_key_without_jwt() -> None:
    """The control API rejects a request carrying only the agreement API key —
    it requires the admin JWT (no API-key fall-through into the control plane).
    """
    event = make_api_event(
        method="GET", path=f"{BASE}/templates", headers={"X-Api-Key": AGREEMENT_API_KEY}
    )
    result = handler(event, None)
    assert int(result["statusCode"]) == 401
    body = json.loads(result["body"])
    assert body.get("reason"), "the 401 carries a TMF-shaped Error body"


def test_f_agreement_api_key_never_leaks_in_a_failure_response() -> None:
    """The agreement API key (the sentinel value the harness's fake secrets
    client serves) appears in no response body on the read surface's failure
    paths — a wrong/missing key is rejected without echoing the expected key."""
    for api_key in (None, "wrong-key", ""):
        status, body = _read_surface_call("/agreement/agr-1", api_key=api_key or None)
        assert status == 401
        blob = json.dumps(body)
        assert AGREEMENT_API_KEY not in blob, "the API key must never be echoed"
        assert "SENTINEL" not in blob or AGREEMENT_API_KEY not in blob
