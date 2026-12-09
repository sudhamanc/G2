"""Unit tests for the dedicated M2M token provider (task 3.3 / ADR-0003).

Covers the client-credentials exchange (fake Secrets Manager + fake token
endpoint), the 55-minute per-warm-environment cache, and — critically — the
sentinel-token ``caplog`` test asserting the secret and token appear in **no**
log record, exception message or response (T-8).
"""

from __future__ import annotations

import json
import logging
from typing import Any, Self

import pytest

from party_account import deps, m2m

SECRET = "super-secret-client-secret-value"
TOKEN = "eyJaccess-token"


class FakeSecrets:
    """Fake Secrets Manager client returning the M2M client secret."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def get_secret_value(self, *, SecretId: str) -> dict[str, Any]:
        self.calls.append(SecretId)
        return {"SecretString": SECRET}


class FakeResponse:
    def __init__(self, body: dict[str, Any]) -> None:
        self._body = json.dumps(body).encode("utf-8")

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


@pytest.fixture
def fake_env(monkeypatch: pytest.MonkeyPatch) -> FakeSecrets:
    secrets = FakeSecrets()
    deps.set_secrets(secrets)
    monkeypatch.setenv("GALAXY_M2M_CLIENT_ID", "client-party-account-m2m")
    monkeypatch.setenv(
        "GALAXY_AUTH_TOKEN_ENDPOINT", "https://token.example.com/oauth2/token"
    )
    m2m.reset_token_cache()
    yield secrets
    m2m.reset_token_cache()
    deps.set_secrets(None)


def _patch_urlopen(
    monkeypatch: pytest.MonkeyPatch, calls: list[Any], body: dict[str, Any]
) -> None:
    def fake_urlopen(request: Any, timeout: float) -> FakeResponse:
        calls.append(request)
        return FakeResponse(body)

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)


def test_token_exchange_returns_access_token(
    fake_env: FakeSecrets, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []
    _patch_urlopen(monkeypatch, calls, {"access_token": TOKEN})
    token = m2m.m2m_token_provider()()
    assert token == TOKEN

    # The secret was read from Secrets Manager under the dedicated path.
    assert fake_env.calls == [m2m.M2M_SECRET_NAME]
    assert m2m.M2M_SECRET_NAME == "galaxy/dev/party-account/m2m-client-secret"

    # The exchange carried the client-credentials grant.
    body = calls[0].data.decode("utf-8")
    assert "grant_type=client_credentials" in body
    assert SECRET in body  # the request body carries it (never logged)


def test_token_is_cached_for_the_warm_environment(
    fake_env: FakeSecrets, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []
    _patch_urlopen(monkeypatch, calls, {"access_token": TOKEN})
    provider = m2m.m2m_token_provider()
    provider()
    provider()
    provider()
    # One exchange, three calls (the 55-minute cache).
    assert len(calls) == 1
    assert fake_env.calls == [m2m.M2M_SECRET_NAME]


def test_missing_env_raises_without_secret_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GALAXY_M2M_CLIENT_ID", raising=False)
    monkeypatch.delenv("GALAXY_AUTH_TOKEN_ENDPOINT", raising=False)
    m2m.reset_token_cache()
    with pytest.raises(RuntimeError) as excinfo:
        m2m.m2m_token_provider()()
    assert SECRET not in str(excinfo.value)
    assert TOKEN not in str(excinfo.value)


def test_exchange_failure_never_echoes_the_request(
    fake_env: FakeSecrets, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_urlopen(request: Any, timeout: float) -> FakeResponse:
        raise OSError("connection refused")

    monkeypatch.setattr("urllib.request.urlopen", failing_urlopen)
    with pytest.raises(RuntimeError) as excinfo:
        m2m.m2m_token_provider()()
    message = str(excinfo.value)
    # The error names only the exception type — never the request (it carries
    # the client secret).
    assert SECRET not in message
    assert "client_secret" not in message
    assert "OSError" in message


def test_secret_and_token_appear_in_no_log_record(
    fake_env: FakeSecrets,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """T-8: the sentinel secret and token appear in no log record."""
    calls: list[Any] = []
    _patch_urlopen(monkeypatch, calls, {"access_token": TOKEN})
    with caplog.at_level(logging.DEBUG):
        token = m2m.m2m_token_provider()()
    assert token == TOKEN
    for record in caplog.records:
        rendered = record.getMessage() + " " + repr(record.__dict__)
        assert SECRET not in rendered, "the client secret leaked into a log record"
        assert TOKEN not in rendered, "the access token leaked into a log record"


def test_secret_is_never_returned_or_stored(
    fake_env: FakeSecrets, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []
    _patch_urlopen(monkeypatch, calls, {"access_token": TOKEN})
    token = m2m.m2m_token_provider()()
    # The returned value is the token, not the secret.
    assert token == TOKEN
    assert SECRET not in token
