"""Unit tests for the dedicated M2M token provider (task 4.1 / ADR-0003).

Covers the client-credentials exchange (fake Secrets Manager + fake token
endpoint), the 55-minute per-warm-environment cache, and — critically — that
the client secret is never logged, cached or returned (T-9/T-10). The same
token serves all three audiences (hub publish, product-ordering reads,
service-catalog reads/evaluation — D3/D4/ADR-0015).
"""

from __future__ import annotations

import json
import logging
from typing import Any, Self

import pytest

from service_ordering import deps, m2m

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
    monkeypatch.setenv("GALAXY_M2M_CLIENT_ID", "client-service-ordering-m2m")
    monkeypatch.setenv(
        "GALAXY_AUTH_TOKEN_ENDPOINT", "https://token.example.com/oauth2/token"
    )
    m2m.reset_token_cache()
    yield secrets
    m2m.reset_token_cache()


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
    assert m2m.M2M_SECRET_NAME == "galaxy/dev/service-ordering/m2m-client-secret"
    # The client-credentials grant carried the secret in the request body...
    assert len(calls) == 1
    body = calls[0].data.decode("utf-8")
    assert "client_credentials" in body
    assert SECRET in body
    # ...but the secret is never the return value.
    assert TOKEN != SECRET


def test_token_is_cached_per_warm_environment(
    fake_env: FakeSecrets, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []
    _patch_urlopen(monkeypatch, calls, {"access_token": TOKEN})
    provider = m2m.m2m_token_provider()
    assert provider() == TOKEN
    assert provider() == TOKEN  # cache hit — no second exchange
    assert len(calls) == 1
    assert len(fake_env.calls) == 1  # the secret was read once


def test_cache_expires_after_ttl(
    fake_env: FakeSecrets, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []
    _patch_urlopen(monkeypatch, calls, {"access_token": TOKEN})
    provider = m2m.m2m_token_provider()
    assert provider() == TOKEN
    # Simulate the 55-minute TTL elapsing.
    m2m._token_cache = (TOKEN, m2m.time.monotonic() - 1)
    assert provider() == TOKEN
    assert len(calls) == 2  # a fresh exchange after expiry


def test_secret_is_never_logged(
    fake_env: FakeSecrets,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[Any] = []
    _patch_urlopen(monkeypatch, calls, {"access_token": TOKEN})
    with caplog.at_level(logging.DEBUG):
        m2m.m2m_token_provider()()
    # No log line contains the secret value (nor the token — T-10).
    for record in caplog.records:
        assert SECRET not in record.getMessage()
        assert SECRET not in repr(record.msg)
        assert TOKEN not in record.getMessage()


def test_token_exchange_error_does_not_echo_the_request(
    fake_env: FakeSecrets, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_urlopen(request: Any, timeout: float) -> Any:
        raise OSError("connection refused")

    monkeypatch.setattr("urllib.request.urlopen", failing_urlopen)
    with pytest.raises(RuntimeError) as exc_info:
        m2m.m2m_token_provider()()
    # The error names only the exception type — never the request (it carries
    # the client secret).
    assert SECRET not in str(exc_info.value)
    assert "OSError" in str(exc_info.value)


def test_missing_env_raises(
    fake_env: FakeSecrets, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GALAXY_M2M_CLIENT_ID")
    with pytest.raises(RuntimeError):
        m2m.m2m_token_provider()()
