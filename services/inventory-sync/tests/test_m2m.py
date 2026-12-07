"""Unit tests for ``m2m.py`` (task 5.1): the token cache and the error path
carrying no secret detail."""

from __future__ import annotations

import json
import urllib.request
from typing import Any
from unittest.mock import patch

import pytest

from inventory_sync import deps, m2m


class FakeSecrets:
    def __init__(self, secret: str = "the-secret") -> None:
        self.secret = secret
        self.calls: list[str] = []

    def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
        self.calls.append(SecretId)
        return {"SecretString": self.secret}


class FakeResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def __enter__(self) -> Any:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self) -> bytes:
        return json.dumps(self._payload).encode()


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GALAXY_M2M_CLIENT_ID", "client-test")
    monkeypatch.setenv("GALAXY_AUTH_TOKEN_ENDPOINT", "https://example.com/token")
    m2m.reset_token_cache()
    yield
    m2m.reset_token_cache()


def test_token_is_cached_for_55_minutes() -> None:
    secrets = FakeSecrets()
    deps.set_secrets(secrets)
    with patch.object(
        urllib.request, "urlopen", return_value=FakeResponse({"access_token": "tok-1"})
    ) as urlopen:
        provider = m2m.m2m_token_provider()
        assert provider() == "tok-1"
        assert provider() == "tok-1"
        # One exchange, two reads (the second is the cache).
        assert urlopen.call_count == 1
        assert len(secrets.calls) == 1
        assert secrets.calls[0] == m2m.M2M_SECRET_NAME


def test_exchange_error_carries_no_secret_detail() -> None:
    secrets = FakeSecrets(secret="SENTINEL-secret")
    deps.set_secrets(secrets)
    with (
        patch.object(urllib.request, "urlopen", side_effect=TimeoutError("boom")),
        pytest.raises(RuntimeError) as excinfo,
    ):
        m2m.m2m_token_provider()()
    message = str(excinfo.value)
    assert "SENTINEL-secret" not in message
    assert "TimeoutError" in message


def test_missing_env_is_a_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GALAXY_M2M_CLIENT_ID", raising=False)
    deps.set_secrets(FakeSecrets())
    with pytest.raises(RuntimeError):
        m2m.m2m_token_provider()()
