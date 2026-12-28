"""Unit tests for m2m.py and target_client.py (task 4.3, design §9, §5.1).

Fake Secrets Manager + token endpoint for the exchange, the 55-minute cache
window, redirect refusal on a real local HTTP server, the submission-time SSRF
guard re-check, and the sentinel-token hygiene assertions (TM-CPQ-01 / T-6):
the secret and the token appear in **no** log record, exception message,
submission record or response.
"""

from __future__ import annotations

import http.server
import json
import logging
import threading
import time
from typing import Any, ClassVar, Self

import pytest

from cpq_simulator import deps, m2m, target_client
from cpq_simulator.target_client import TargetCallError, TargetClient, TargetResponse

SENTINEL_SECRET = "SENTINEL-CLIENT-SECRET"
SENTINEL_TOKEN = "SENTINEL-ACCESS-TOKEN"


# ---------------------------------------------------------------------------
# m2m token exchange
# ---------------------------------------------------------------------------


class FakeSecretsManager:
    def __init__(self) -> None:
        self.reads: list[str] = []

    def get_secret_value(self, SecretId: str) -> dict[str, Any]:
        self.reads.append(SecretId)
        return {"SecretString": SENTINEL_SECRET}


class FakeTokenResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None


@pytest.fixture
def m2m_env(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[FakeSecretsManager, list[dict[str, Any]]]:
    """Env + fake secrets + a recording fake token endpoint."""
    monkeypatch.setenv("GALAXY_CPQ_M2M_CLIENT_ID", "client-cpq-m2m")
    monkeypatch.setenv("GALAXY_AUTH_TOKEN_ENDPOINT", "https://cognito.example/token")
    monkeypatch.setenv(
        "GALAXY_CPQ_M2M_SECRET_NAME", "galaxy/dev/cpq-simulator/m2m-client-secret"
    )
    secrets = FakeSecretsManager()
    deps.set_secrets(secrets)
    calls: list[dict[str, Any]] = []

    def fake_urlopen(request: Any, timeout: float | None = None) -> Any:
        calls.append({"url": request.full_url, "body": request.data})
        return FakeTokenResponse(
            {"access_token": SENTINEL_TOKEN, "token_type": "Bearer"}
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    m2m.reset_token_cache()
    yield secrets, calls
    m2m.reset_token_cache()


def test_token_exchange_reads_the_secret_and_exchanges(m2m_env: Any) -> None:
    secrets, calls = m2m_env
    token = m2m.get_token()
    assert token == SENTINEL_TOKEN
    assert secrets.reads == ["galaxy/dev/cpq-simulator/m2m-client-secret"]
    assert len(calls) == 1
    assert b"grant_type=client_credentials" in calls[0]["body"]
    assert (
        SENTINEL_SECRET.encode() in calls[0]["body"]
    )  # the secret went to the endpoint…


def test_token_is_cached_for_55_minutes(m2m_env: Any) -> None:
    _secrets, calls = m2m_env
    m2m.get_token()
    m2m.get_token()
    m2m.get_token()
    assert len(calls) == 1  # one exchange, three calls
    # force expiry → a fresh exchange
    m2m._token_cache = (SENTINEL_TOKEN, time.monotonic() - 1)
    m2m.get_token()
    assert len(calls) == 2


def test_exchange_failure_never_echoes_the_secret(
    m2m_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _secrets, _calls = m2m_env

    def exploding_urlopen(request: Any, timeout: float | None = None) -> Any:
        raise OSError(
            f"connection refused to {request.full_url} with body {request.data}"
        )

    monkeypatch.setattr("urllib.request.urlopen", exploding_urlopen)
    # RC-3: a token-endpoint outage is a dependency outage — the dedicated
    # TokenUnavailableError (a RuntimeError subclass) the submission path
    # maps to 503 ServiceUnavailable.
    with pytest.raises(m2m.TokenUnavailableError) as exc:
        m2m.get_token()
    message = str(exc.value)
    assert SENTINEL_SECRET not in message
    assert "SENTINEL" not in message
    # only the exception type is named
    assert "OSError" in message


def test_secret_and_token_appear_in_no_log_record(
    m2m_env: Any, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG):
        m2m.get_token()
    for record in caplog.records:
        rendered = record.getMessage() + " ".join(str(arg) for arg in record.args)
        assert SENTINEL_SECRET not in rendered
        assert SENTINEL_TOKEN not in rendered


def test_missing_env_fails_without_leaking(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GALAXY_CPQ_M2M_CLIENT_ID", raising=False)
    monkeypatch.delenv("GALAXY_AUTH_TOKEN_ENDPOINT", raising=False)
    m2m.reset_token_cache()
    # RC-3: missing M2M config is a dependency outage, not an internal error.
    with pytest.raises(m2m.TokenUnavailableError):
        m2m.get_token()


# ---------------------------------------------------------------------------
# target client — real local HTTP server (redirect refusal, paths, headers)
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _stub_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """The local test server is plain http; the guard is exercised by its own
    tests (test_url_guard.py and the re-check test below), not here."""
    monkeypatch.setattr(
        target_client, "validate_target_url", lambda url, **kwargs: None
    )


class RecordingHandler(http.server.BaseHTTPRequestHandler):
    requests: ClassVar[list[dict[str, Any]]] = []  # class-level: shared across handlers

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        RecordingHandler.requests.append(
            {
                "path": self.path,
                "headers": dict(self.headers),
                "body": body,
            }
        )
        if self.path.startswith("/redirect"):
            self.send_response(302)
            self.send_header("Location", "/evil")
            self.end_headers()
            self.wfile.write(b'{"moved": true}')
            return
        if self.path.startswith("/evil"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"evil": true}')
            return
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(
            json.dumps(
                {"@type": "ProductOrder", "id": "po-1", "state": "acknowledged"}
            ).encode()
        )

    def log_message(self, format: str, *args: Any) -> None:  # silence the server
        return


@pytest.fixture
def local_server() -> Any:
    RecordingHandler.requests = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RecordingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    thread.join(timeout=5)


def _client() -> TargetClient:
    return TargetClient(token_provider=lambda: SENTINEL_TOKEN)


def test_product_order_path_and_headers(local_server: str) -> None:
    response = _client().post_product_order(
        local_server,
        body={"@type": "ProductOrder"},
        external_id="ext-1",
        idempotency_key="key-1",
        correlation_id="corr-1",
        timeout_s=5,
    )
    assert response.status == 201
    assert response.body["id"] == "po-1"
    request = RecordingHandler.requests[0]
    assert request["path"] == "/tmf-api/productOrderingManagement/v5/productOrder"
    assert request["headers"]["Idempotency-Key"] == "key-1"
    assert request["headers"]["Authorization"] == f"Bearer {SENTINEL_TOKEN}"
    assert request["headers"]["X-Correlation-Id"] == "corr-1"
    assert request["headers"]["X-External-Id"] == "ext-1"


def test_cancel_product_order_path(local_server: str) -> None:
    _client().post_cancel_product_order(
        local_server,
        body={"@type": "CancelProductOrder"},
        external_id="ext-1",
        idempotency_key="key-1",
        correlation_id="corr-1",
        timeout_s=5,
    )
    assert (
        RecordingHandler.requests[0]["path"]
        == "/tmf-api/productOrderingManagement/v5/cancelProductOrder"
    )


def test_redirects_are_never_followed(local_server: str) -> None:
    """TM-CPQ-01: a 3xx target response is not followed — the M2M Bearer
    cannot be redirected to another host."""
    response = _client().post_product_order(
        local_server + "/redirect",
        body={"@type": "ProductOrder"},
        external_id="ext-1",
        idempotency_key="key-1",
        correlation_id="corr-1",
        timeout_s=5,
    )
    assert response.status == 302  # surfaced, not followed
    paths = [request["path"] for request in RecordingHandler.requests]
    assert any(path.startswith("/redirect") for path in paths)
    assert not any(path.startswith("/evil") for path in paths)  # never contacted


def test_guard_is_rerun_on_every_submission(monkeypatch: pytest.MonkeyPatch) -> None:
    """TM-CPQ-01: the SSRF guard re-runs on every submission (not just config)."""
    seen: list[str] = []

    def recording_guard(url: str, **kwargs: Any) -> None:
        seen.append(url)

    monkeypatch.setattr(target_client, "validate_target_url", recording_guard)
    client = TargetClient(
        token_provider=lambda: SENTINEL_TOKEN, opener=_ExplodingOpener()
    )
    with pytest.raises(TargetCallError):
        client.post_product_order(
            "https://abc123.execute-api.us-east-2.amazonaws.com",
            body={},
            external_id="ext-1",
            idempotency_key="key-1",
            correlation_id="corr-1",
            timeout_s=5,
        )
    assert seen == [
        "https://abc123.execute-api.us-east-2.amazonaws.com/tmf-api/productOrderingManagement/v5/productOrder"
    ]


class _ExplodingOpener:
    """An opener whose open() always fails with a connection error."""

    def open(self, request: Any, timeout: float | None = None) -> Any:
        raise OSError("connection refused")


def test_connection_errors_are_retryable_target_call_errors() -> None:
    client = TargetClient(
        token_provider=lambda: SENTINEL_TOKEN, opener=_ExplodingOpener()
    )
    with pytest.raises(TargetCallError) as exc:
        client.post_product_order(
            "https://example.com",
            body={},
            external_id="ext-1",
            idempotency_key="key-1",
            correlation_id="corr-1",
            timeout_s=5,
        )
    # the message names only the exception type — never the request
    assert "Bearer" not in str(exc.value)
    assert SENTINEL_TOKEN not in str(exc.value)


def test_target_response_parses_json_and_text() -> None:
    assert TargetResponse(200, {"a": 1}).body == {"a": 1}
    assert TargetResponse(200, "plain").body == "plain"


# ---------------------------------------------------------------------------
# regression (board m-0239): the production get_target_client() wiring
# ---------------------------------------------------------------------------
#
# The suite's ``api`` fixture injects a FakeTargetClient via
# ``deps.set_target_client`` (bypassing ``get_target_client``), and the
# client tests above build ``TargetClient(token_provider=lambda: ...)``
# directly — so no test exercised the production wiring. The defect:
# ``deps.get_target_client()`` passed ``get_token_provider`` (which RETURNS
# the provider callable) as the client's token provider, so ``_post`` used
# the callable's *return value of the provider* — ``m2m.get_token`` itself —
# as the bearer string: ``Authorization: Bearer <function get_token at
# 0x...>``, rejected by the stub with 401 InvalidToken, and the M2M exchange
# never ran. These tests drive the full submission path through
# ``deps.get_target_client()`` so that wiring stays covered.


@pytest.fixture
def wired_api(_moto_aws: Any, monkeypatch: pytest.MonkeyPatch, m2m_env: Any) -> Any:
    """The full handler stack over the PRODUCTION target-client wiring.

    Unlike the ``api`` fixture, the target-client seam is left **empty** so
    ``deps.get_target_client()`` builds the real ``TargetClient`` with the
    real ``m2m.get_token`` provider (fakes at the AWS/network edge only:
    moto tables, fake Secrets Manager, fake token endpoint). The router's
    SSRF guard is stubbed for the loopback test server — the guard itself
    has its own tests (``test_url_guard.py``).
    """
    import boto3
    from cpq_testkit import IDEMPOTENCY_TABLE, STATE_TABLE, Api

    from cpq_simulator import router as router_module
    from cpq_simulator.store import CpqSimulatorStore

    monkeypatch.setattr(router_module, "validate_target_url", lambda url, **kw: None)
    deps.set_sleep(lambda _seconds: None)
    dynamodb = boto3.resource("dynamodb", region_name="us-east-2")
    client = dynamodb.meta.client
    for table_name in (STATE_TABLE, IDEMPOTENCY_TABLE):
        try:
            client.delete_table(TableName=table_name)
        except client.exceptions.ResourceNotFoundException:
            pass
    dynamodb.create_table(
        TableName=STATE_TABLE,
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
        TableName=IDEMPOTENCY_TABLE,
        KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    deps.set_store(CpqSimulatorStore(STATE_TABLE))
    yield Api()


def test_production_wiring_sends_the_m2m_token_string(
    wired_api: Any, m2m_env: Any, local_server: str
) -> None:
    """Regression for board m-0239 (deploy 9.2 blocker).

    A submission driven through ``deps.get_target_client()`` must run the
    real M2M exchange and send the token **string** as the Bearer — never
    the provider callable's repr.
    """
    client = wired_api
    status, _config, _headers = client.call(
        "PUT", "/config", {"targetUrl": local_server}
    )
    assert status == 200
    status, record, _headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "m2m-wiring-1"}
    )
    assert status == 201
    assert record["status"] == "completed"
    assert record["responseStatus"] == 201
    assert record["orderId"] == "po-1"

    # The real M2M exchange ran (the defect never invoked m2m.get_token).
    _secrets, calls = m2m_env
    assert len(calls) == 1
    # The target received the token string — not a function repr.
    request = RecordingHandler.requests[0]
    authorization = request["headers"]["Authorization"]
    assert authorization == f"Bearer {SENTINEL_TOKEN}"
    assert "function" not in authorization


def test_production_wiring_resolves_the_token_per_request(
    wired_api: Any, m2m_env: Any, local_server: str
) -> None:
    """The bearer is resolved at request time: a second submission reuses
    the cached token (one exchange, two submissions) and still sends the
    token string — the provider is looked up per request, so swapping the
    seam is honoured by an already-built client."""
    client = wired_api
    status, _config, _headers = client.call(
        "PUT", "/config", {"targetUrl": local_server}
    )
    assert status == 200
    status, record, _headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "m2m-wiring-2"}
    )
    assert status == 201
    assert record["status"] == "completed"
    # Swap the seam after the client was built: the wrapper must honour it.
    deps.set_token_provider(lambda: "SWAPPED-TOKEN")
    status, record, _headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "m2m-wiring-3"}
    )
    assert status == 201
    assert record["status"] == "completed"
    _secrets, calls = m2m_env
    assert len(calls) == 1  # the swapped provider never exchanged a token
    authorizations = [
        request["headers"]["Authorization"] for request in RecordingHandler.requests
    ]
    assert authorizations == [
        f"Bearer {SENTINEL_TOKEN}",
        "Bearer SWAPPED-TOKEN",
    ]
