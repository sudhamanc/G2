"""Unit tests for galaxy_common.handler (task 8.1) and galaxy_common.testing (8.2).

DynamoDB is mocked with moto for the idempotency cases; no AWS needed.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tomllib
import warnings
from pathlib import Path
from typing import Any

import boto3
import pytest
from moto import mock_aws

from galaxy_common.db import OccExhaustedError
from galaxy_common.handler import TmfResponse, parse_request, tmf_handler
from galaxy_common.idempotency import IdempotencySpec
from galaxy_common.testing import make_api_event, parse_log_lines

TABLE = "galaxy-idempotency-handler-test"
ACCESS_KEY_ID = "AKIAIOSFODNN7EXAMPLE"


class FakeLambdaContext:
    function_name = "test-func"

    def get_remaining_time_in_millis(self) -> int:
        return 300000


@pytest.fixture
def moto_table(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("IDEMPOTENCY_TABLE_NAME", TABLE)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "galaxy-handler-test")
    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield TABLE


# --------------------------------------------------------------------------
# parse_request — query parsing (build-1: blank values are kept)
# --------------------------------------------------------------------------


def test_parse_request_keeps_blank_query_values() -> None:
    """A present-but-empty query parameter (``?status=``) is kept as "" so
    handlers can validate it (an empty enum value is a schema violation),
    rather than being dropped and mistaken for an absent parameter
    (build-1 / D-2)."""
    event = make_api_event(method="GET", path="/user", query_string="status=&limit=2")
    request = parse_request(event)
    assert request.query["status"] == ""  # blank kept, not dropped
    assert request.query["limit"] == "2"


def test_parse_request_absent_param_is_not_present() -> None:
    """An absent parameter is not in the query dict (``.get`` returns None)."""
    event = make_api_event(method="GET", path="/user", query_string="limit=2")
    request = parse_request(event)
    assert "status" not in request.query
    assert request.query.get("status") is None


def test_parse_request_repeated_params_collapse_to_first() -> None:
    """Repeated query parameters collapse to the first value (review-code-8)."""
    event = make_api_event(method="GET", path="/x", query_string="a=1&a=2")
    request = parse_request(event)
    assert request.query["a"] == "1"


# --------------------------------------------------------------------------
# 8.1 — handler factory guarantees
# --------------------------------------------------------------------------


def test_unmapped_exception_contained_500(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unmapped exception is contained as a TMF-shaped 500 and logged with the
    request's correlation id; no stack trace or exception text in the body."""
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "galaxy-contained-test")

    def business(request: Any) -> TmfResponse:
        raise RuntimeError("db connection string leaked: postgres://user:pass@host")

    handler = tmf_handler(business, exempt=True)
    event = make_api_event(
        method="POST", path="/test", headers={"X-Correlation-Id": "corr-123"}
    )
    response = handler(event, FakeLambdaContext())

    assert response["statusCode"] == 500
    body = json.loads(response["body"])
    assert body["code"] and body["reason"]
    assert body["reason"] == "InternalServerError"
    # RC-02: no stack trace, exception text, or config in the response body.
    assert "postgres" not in response["body"]
    assert "Traceback" not in response["body"]
    assert "leaked" not in response["body"]
    assert "RuntimeError" not in response["body"]

    # The failure is logged (with the correlation id) for diagnosis.
    logs = parse_log_lines(capsys.readouterr().out)
    assert any(
        record.get("correlation_id") == "corr-123" and record.get("level") == "ERROR"
        for record in logs
    )


def test_500_matches_tmf_error_shape() -> None:
    """The contained 500 body matches the declared TMF Error shape."""
    os.environ["POWERTOOLS_SERVICE_NAME"] = "galaxy-shape-test"

    def business(request: Any) -> TmfResponse:
        raise RuntimeError("boom")

    handler = tmf_handler(business, exempt=True)
    response = handler(make_api_event(method="POST", path="/test"), FakeLambdaContext())

    assert response["statusCode"] == 500
    body = json.loads(response["body"])
    # Only TMF Error fields are present (the declared response set is intact).
    assert set(body) <= {
        "code",
        "reason",
        "message",
        "status",
        "referenceError",
        "@type",
    }
    assert body["code"] == "500"
    assert body["reason"] == "InternalServerError"
    assert body["message"] == "Internal service error"


def test_credential_absent_from_error_body() -> None:
    """A credential in the exception text never reaches the response body."""
    os.environ["POWERTOOLS_SERVICE_NAME"] = "galaxy-cred-test"

    def business(request: Any) -> TmfResponse:
        raise RuntimeError(f"upstream rejected key {ACCESS_KEY_ID}")

    handler = tmf_handler(business, exempt=True)
    response = handler(make_api_event(method="POST", path="/test"), FakeLambdaContext())

    assert response["statusCode"] == 500
    assert ACCESS_KEY_ID not in response["body"]


def test_mapped_downstream_exception_uses_mapped_status() -> None:
    """A recognised downstream failure (OCC exhaustion) maps to its TMF status,
    not the contained 500 (tmf.map_exception is used by the factory)."""
    os.environ["POWERTOOLS_SERVICE_NAME"] = "galaxy-occ-test"

    def business(request: Any) -> TmfResponse:
        raise OccExhaustedError(attempts=5)

    handler = tmf_handler(business, exempt=True)
    response = handler(make_api_event(method="POST", path="/test"), FakeLambdaContext())

    assert response["statusCode"] == 503
    body = json.loads(response["body"])
    assert body["code"] == "503"
    assert body["reason"] == "ServiceUnavailable"


def test_correlation_inherited_and_echoed(capsys: pytest.CaptureFixture[str]) -> None:
    """A valid inbound correlation id is on every log record and echoed back."""
    os.environ["POWERTOOLS_SERVICE_NAME"] = "galaxy-corr-test"

    def business(request: Any) -> TmfResponse:
        return TmfResponse(201, {"id": "1"})

    handler = tmf_handler(business, exempt=True)
    event = make_api_event(
        method="POST", path="/test", headers={"X-Correlation-Id": "corr-echo"}
    )
    response = handler(event, FakeLambdaContext())

    # ICA-14: one casing convention — every response header key is lower-cased.
    assert response["headers"]["x-correlation-id"] == "corr-echo"
    assert response["headers"]["content-type"] == "application/json"
    assert "X-Correlation-Id" not in response["headers"]
    logs = parse_log_lines(capsys.readouterr().out)
    assert logs
    assert all(record.get("correlation_id") == "corr-echo" for record in logs)


def test_missing_correlation_generated(capsys: pytest.CaptureFixture[str]) -> None:
    """Without a header a fresh id is generated, logged and echoed."""
    os.environ["POWERTOOLS_SERVICE_NAME"] = "galaxy-gen-test"

    def business(request: Any) -> TmfResponse:
        return TmfResponse(200, {"ok": True})

    handler = tmf_handler(business, exempt=True)
    response = handler(make_api_event(method="POST", path="/test"), FakeLambdaContext())

    echoed = response["headers"]["x-correlation-id"]
    assert echoed
    logs = parse_log_lines(capsys.readouterr().out)
    assert all(record.get("correlation_id") == echoed for record in logs)


def test_invalid_body_maps_to_400() -> None:
    """A body that is not a JSON object is a generic 400 InvalidInput."""
    os.environ["POWERTOOLS_SERVICE_NAME"] = "galaxy-400-test"

    def business(request: Any) -> TmfResponse:  # pragma: no cover - never reached
        return TmfResponse(200, {})

    handler = tmf_handler(business, exempt=True)
    event = make_api_event(method="POST", path="/test", body="[1,2,3]")  # not an object
    response = handler(event, FakeLambdaContext())

    assert response["statusCode"] == 400
    body = json.loads(response["body"])
    assert body["code"] == "400"
    assert body["reason"] == "InvalidInput"


def test_failed_command_does_not_consume_key(moto_table: str) -> None:
    """An unmapped exception deletes the IN_PROGRESS record; a retry re-executes."""
    counter = [0]

    def business(request: Any) -> TmfResponse:
        counter[0] += 1
        raise RuntimeError("boom")

    handler = tmf_handler(
        business,
        idempotency=IdempotencySpec(
            natural_key=lambda r: (r.json or {}).get("externalId")
        ),
        exempt=True,
    )
    event = make_api_event(
        method="POST",
        path="/test",
        headers={"Idempotency-Key": "key-1"},
        body={"externalId": "ext-1"},
    )

    first = handler(event, FakeLambdaContext())
    assert first["statusCode"] == 500

    # The IN_PROGRESS record was deleted — the key was not consumed.
    items = boto3.client("dynamodb", region_name="us-east-2").scan(
        TableName=moto_table
    )["Items"]
    assert items == []

    # A retry with the same key re-executes the command.
    second = handler(event, FakeLambdaContext())
    assert second["statusCode"] == 500
    assert counter[0] == 2


def test_tmf_api_error_response_is_not_persisted(moto_table: str) -> None:
    """ICA-03: a command whose core raises ``TmfApiError`` returns the mapped
    error response **and persists no record** — the error propagates through
    the ``@idempotent`` decorator (which deletes the IN_PROGRESS record), so a
    transient fail-closed 503 (or a 400 the client fixes and resubmits) cannot
    poison the Idempotency-Key for 24 h."""
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    counter = [0]

    def business(request: Any) -> TmfResponse:
        counter[0] += 1
        # A transient downstream failure (e.g. the policy service outage the
        # fail-closed path maps to 503).
        raise TmfApiError(TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="TestOutage")

    handler = tmf_handler(
        business,
        idempotency=IdempotencySpec(
            natural_key=lambda r: (r.json or {}).get("externalId")
        ),
        exempt=True,
    )
    event = make_api_event(
        method="POST",
        path="/test",
        headers={"Idempotency-Key": "key-transient"},
        body={"externalId": "ext-1"},
    )

    first = handler(event, FakeLambdaContext())
    assert first["statusCode"] == 503
    body = json.loads(first["body"])
    assert body["reason"] == "TestOutage"

    # No COMPLETE (or IN_PROGRESS) record was persisted for the key.
    items = boto3.client("dynamodb", region_name="us-east-2").scan(
        TableName=moto_table
    )["Items"]
    assert items == []

    # A retry with the same key re-executes the command (the key was not
    # consumed): once the downstream recovers, the command can succeed.
    second = handler(event, FakeLambdaContext())
    assert second["statusCode"] == 503
    assert counter[0] == 2


def test_tmf_validation_error_response_is_not_persisted(moto_table: str) -> None:
    """ICA-03: a 400 from the core does not consume the key either — the
    client fixes the payload and resubmits with the same key, and the command
    executes (it is not replayed as the stale 400)."""
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    counter = [0]

    def business(request: Any) -> TmfResponse:
        counter[0] += 1
        if counter[0] == 1:
            raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")
        return TmfResponse(201, {"id": "order-1"})

    handler = tmf_handler(
        business,
        idempotency=IdempotencySpec(
            natural_key=lambda r: (r.json or {}).get("externalId")
        ),
        exempt=True,
    )
    event = make_api_event(
        method="POST",
        path="/test",
        headers={"Idempotency-Key": "key-fixed"},
        body={"externalId": "ext-1"},
    )

    first = handler(event, FakeLambdaContext())
    assert first["statusCode"] == 400

    # The resubmission with the same key executes again (and succeeds) — it is
    # not replayed as the stored 400.
    second = handler(event, FakeLambdaContext())
    assert second["statusCode"] == 201
    assert counter[0] == 2
    # The successful result is what gets persisted now.
    items = boto3.client("dynamodb", region_name="us-east-2").scan(
        TableName=moto_table
    )["Items"]
    assert len(items) == 1


def test_replay_carries_current_correlation_id(moto_table: str) -> None:
    """A duplicate replays the stored body but carries the current request's id."""
    os.environ["POWERTOOLS_SERVICE_NAME"] = "galaxy-replay-test"

    def business(request: Any) -> TmfResponse:
        return TmfResponse(201, {"id": "order-1"})

    handler = tmf_handler(
        business,
        idempotency=IdempotencySpec(
            natural_key=lambda r: (r.json or {}).get("externalId")
        ),
        exempt=True,
    )
    event_first = make_api_event(
        method="POST",
        path="/test",
        headers={"Idempotency-Key": "key-1", "X-Correlation-Id": "corr-first"},
        body={"externalId": "ext-1"},
    )
    event_replay = make_api_event(
        method="POST",
        path="/test",
        headers={"Idempotency-Key": "key-1", "X-Correlation-Id": "corr-second"},
        body={"externalId": "ext-1"},
    )

    first = handler(event_first, FakeLambdaContext())
    replay = handler(event_replay, FakeLambdaContext())

    assert first["statusCode"] == 201
    assert replay["statusCode"] == 201
    assert json.loads(first["body"]) == json.loads(replay["body"])  # same stored body
    # R-3: the replay carries the *current* request's correlation id
    # (lower-cased key — ICA-14).
    assert first["headers"]["x-correlation-id"] == "corr-first"
    assert replay["headers"]["x-correlation-id"] == "corr-second"


def test_duplicate_returns_original_result(moto_table: str) -> None:
    """A sequential duplicate returns the original result with one side effect."""
    os.environ["POWERTOOLS_SERVICE_NAME"] = "galaxy-dup-test"
    counter = [0]

    def business(request: Any) -> TmfResponse:
        counter[0] += 1
        return TmfResponse(201, {"id": "order-1"})

    handler = tmf_handler(
        business,
        idempotency=IdempotencySpec(
            natural_key=lambda r: (r.json or {}).get("externalId")
        ),
        exempt=True,
    )
    event = make_api_event(
        method="POST",
        path="/test",
        headers={"Idempotency-Key": "key-1"},
        body={"externalId": "ext-1"},
    )

    first = handler(event, FakeLambdaContext())
    second = handler(event, FakeLambdaContext())

    assert counter[0] == 1
    # Same status and body (the correlation-id header differs per request).
    assert first["statusCode"] == second["statusCode"] == 201
    assert json.loads(first["body"]) == json.loads(second["body"])


# --------------------------------------------------------------------------
# 8.2 — testing module TM-05 guards
# --------------------------------------------------------------------------


def test_testing_extra_declared_in_pyproject() -> None:
    """The [testing] optional-dependency extra is declared (TM-05 packaging guard)."""
    pyproject = Path(__file__).parents[1] / "pyproject.toml"
    with pyproject.open("rb") as handle:
        data = tomllib.load(handle)
    optional = data["project"].get("optional-dependencies", {})
    assert "testing" in optional


def _run_import_subprocess(extra_env: dict[str, str], drop: tuple[str, ...]) -> str:
    env = {key: value for key, value in os.environ.items() if key not in drop}
    env.update(extra_env)
    proc = subprocess.run(
        [
            sys.executable,
            "-W",
            "always::UserWarning",
            "-c",
            "import galaxy_common.testing",
        ],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    return proc.stdout + proc.stderr


def test_import_warning_fires_outside_test_context() -> None:
    """Importing without PYTEST_CURRENT_TEST / override emits the UserWarning."""
    output = _run_import_subprocess(
        {}, drop=("PYTEST_CURRENT_TEST", "GALAXY_ALLOW_TESTING_IMPORT")
    )
    assert "TEST-ONLY" in output


def test_import_warning_suppressed_with_override() -> None:
    """GALAXY_ALLOW_TESTING_IMPORT=1 suppresses the warning (demo contexts)."""
    output = _run_import_subprocess(
        {"GALAXY_ALLOW_TESTING_IMPORT": "1"}, drop=("PYTEST_CURRENT_TEST",)
    )
    assert "TEST-ONLY" not in output


def test_no_warning_inside_pytest(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inside pytest (PYTEST_CURRENT_TEST set) the check does not warn."""
    monkeypatch.delenv("GALAXY_ALLOW_TESTING_IMPORT", raising=False)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "test_no_warning_inside_pytest (call)")
    testing_module = sys.modules["galaxy_common.testing"]  # already imported at top
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        testing_module._check_test_context()
    assert not any("TEST-ONLY" in str(w.message) for w in caught)


# --------------------------------------------------------------------------
# TM-02 — auth required-by-default (task 3.3)
# --------------------------------------------------------------------------

from types import SimpleNamespace

import jwt as pyjwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from galaxy_common.auth import (
    AuthConfig,
    Caller,
    current_caller,
    get_resolver,
    reset_jwks_resolvers,
)

_AUTH_ISSUER = "https://cognito-idp.us-east-2.amazonaws.com/us-east-2_test"
_AUTH_JWKS_URL = f"{_AUTH_ISSUER}/.well-known/jwks.json"
_AUTH_AUDIENCE = ("client-web",)


@pytest.fixture(scope="module")
def _rsa_key() -> tuple[str, str]:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    public_pem = (
        private.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )
    return private_pem, public_pem


@pytest.fixture
def auth_config() -> AuthConfig:
    return AuthConfig(
        issuer=_AUTH_ISSUER, audience=_AUTH_AUDIENCE, jwks_url=_AUTH_JWKS_URL
    )


@pytest.fixture
def fake_jwks(_rsa_key: tuple[str, str]) -> Any:
    """Install a fake JWKS resolver serving the module's public key."""
    _private_pem, public_pem = _rsa_key

    class _Client:
        def get_signing_key_from_jwt(self, token: str) -> Any:
            return SimpleNamespace(key=public_pem)

    reset_jwks_resolvers()
    get_resolver(_AUTH_JWKS_URL, client_factory=lambda _url: _Client())
    yield
    reset_jwks_resolvers()


def _bearer_event(token: str, **kwargs: Any) -> dict[str, Any]:
    headers = dict(kwargs.pop("headers", None) or {})
    headers["Authorization"] = f"Bearer {token}"
    return make_api_event(headers=headers, **kwargs)


def _access_token(private_pem: str, **overrides: Any) -> str:
    import time as _time

    now = int(_time.time())
    claims: dict[str, Any] = {
        "sub": "user-42",
        "token_use": "access",
        "iss": _AUTH_ISSUER,
        "exp": now + 3600,
        "iat": now,
        "client_id": "client-web",
        "aud": "client-web",
    }
    claims.update(overrides)
    return pyjwt.encode(claims, private_pem, algorithm="RS256", headers={"kid": "k1"})


def test_construction_without_auth_decision_raises() -> None:
    """TM-02: tmf_handler(...) with no auth decision raises at construction."""

    def business(request: Any) -> TmfResponse:
        return TmfResponse(200, {"ok": True})

    with pytest.raises(ValueError, match="auth decision"):
        tmf_handler(business)


def test_construction_with_both_auth_and_exempt_raises(
    auth_config: AuthConfig,
) -> None:
    def business(request: Any) -> TmfResponse:
        return TmfResponse(200, {"ok": True})

    with pytest.raises(ValueError):
        tmf_handler(business, auth=auth_config, exempt=True)


def test_construction_with_explicit_exempt_succeeds() -> None:
    def business(request: Any) -> TmfResponse:
        return TmfResponse(200, {"ok": True})

    assert callable(tmf_handler(business, exempt=True))


def test_protected_handler_rejects_missing_token_with_tmf_401(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    auth_config: AuthConfig,
) -> None:
    """No token → TMF-shaped 401 (code/reason non-empty), the core never runs,
    and the 401 log carries the request's correlation id."""
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "galaxy-tm02-401")
    called = [0]

    def business(request: Any) -> TmfResponse:
        called[0] += 1
        return TmfResponse(200, {"ok": True})

    handler = tmf_handler(business, auth=auth_config, handler_name="tm02")
    event = make_api_event(
        method="GET", path="/role", headers={"X-Correlation-Id": "corr-401"}
    )
    result = handler(event, FakeLambdaContext())

    assert result["statusCode"] == 401
    body = json.loads(result["body"])
    assert body["code"] != "" and body["reason"] != ""
    assert body["reason"] == "MissingToken"
    assert result["headers"]["x-correlation-id"] == "corr-401"
    assert called[0] == 0  # the core never ran
    # The 401 log record carries the request's correlation id.
    logs = parse_log_lines(capsys.readouterr().out)
    assert any(
        record.get("correlation_id") == "corr-401"
        and record.get("message") == "authentication failed"
        for record in logs
    )


def test_verified_principal_reaches_the_core_and_is_reset(
    monkeypatch: pytest.MonkeyPatch,
    auth_config: AuthConfig,
    fake_jwks: Any,
    _rsa_key: tuple[str, str],
) -> None:
    """With a valid token the core runs with the verified caller in the
    contextvar; after the request the contextvar is reset (no leak across
    invocations in a warm environment)."""
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "galaxy-tm02-ok")
    seen: dict[str, Any] = {}

    def business(request: Any) -> TmfResponse:
        caller = current_caller()
        seen["caller"] = caller
        return TmfResponse(200, {"ok": True})

    handler = tmf_handler(business, auth=auth_config, handler_name="tm02")
    token = _access_token(_rsa_key[0])
    result = handler(_bearer_event(token), FakeLambdaContext())

    assert result["statusCode"] == 200
    assert seen["caller"] == Caller(kind="user", subject="user-42", roles=())
    assert current_caller() is None  # reset after the request


def test_verified_principal_reaches_the_idempotency_gateway(
    monkeypatch: pytest.MonkeyPatch,
    moto_table: str,
    auth_config: AuthConfig,
    fake_jwks: Any,
    _rsa_key: tuple[str, str],
) -> None:
    """TM-01 binding: the authenticated principal scopes the idempotency key —
    the gateway sees the verified caller (resolve_principal reads it)."""
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "galaxy-tm02-idem")
    from galaxy_common.idempotency import resolve_principal

    seen: dict[str, Any] = {}

    def business(request: Any) -> TmfResponse:
        seen["principal"] = resolve_principal({})
        return TmfResponse(201, {"id": "role-1"})

    handler = tmf_handler(
        business,
        auth=auth_config,
        idempotency=IdempotencySpec(required=True),
        handler_name="tm02-idem",
    )
    token = _access_token(_rsa_key[0])
    event = _bearer_event(
        token,
        method="POST",
        path="/role",
        headers={"Idempotency-Key": "key-shared"},
        body={"name": "role-a"},
    )
    result = handler(event, FakeLambdaContext())

    assert result["statusCode"] == 201
    # The principal the gateway stamped is the verified subject.
    assert seen["principal"] == "user-42"
