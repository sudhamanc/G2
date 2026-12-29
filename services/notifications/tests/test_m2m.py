"""M2M token provider tests: the client-credentials exchange is cached per
warm environment, and a cold start reads the secret and exchanges once."""

from __future__ import annotations

import json
from typing import Any, Self

import pytest

from notifications import deps, m2m


class _FakeSecrets:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
        self.calls.append(SecretId)
        return {"SecretString": "client-secret-value"}


class _FakeResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self) -> bytes:
        return json.dumps(self._payload).encode()


def test_token_is_cached_and_reset_invalidates_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secrets = _FakeSecrets()
    deps.set_secrets(secrets)
    monkeypatch.setenv("GALAXY_M2M_CLIENT_ID", "client-notifications")
    monkeypatch.setenv(
        "GALAXY_AUTH_TOKEN_ENDPOINT", "https://auth.example.internal/token"
    )

    calls: list[Any] = []

    def fake_urlopen(request: Any, timeout: float = 10) -> _FakeResponse:
        calls.append(request)
        return _FakeResponse({"access_token": "token-1"})

    monkeypatch.setattr(m2m.urllib.request, "urlopen", fake_urlopen)

    provider = m2m.m2m_token_provider()
    assert provider() == "token-1"
    assert provider() == "token-1"
    assert len(calls) == 1
    assert len(secrets.calls) == 1

    m2m.reset_token_cache()
    assert provider() == "token-1"
    assert len(calls) == 2
    assert len(secrets.calls) == 2
