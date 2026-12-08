"""Unit tests for the M2M token provider (task 5.1): the cached
client-credentials grant and the secret-hygiene error path."""

from __future__ import annotations

import json
from typing import Any, Self

import pytest

from project_management import deps, m2m


def test_missing_env_raises_without_secret_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The error path carries no secret detail (names only the requirement)."""
    monkeypatch.delenv("GALAXY_M2M_CLIENT_ID", raising=False)
    monkeypatch.delenv("GALAXY_AUTH_TOKEN_ENDPOINT", raising=False)
    m2m.reset_token_cache()
    with pytest.raises(RuntimeError) as excinfo:
        m2m.m2m_token_provider()()
    assert "GALAXY_M2M_CLIENT_ID" in str(excinfo.value)


def test_token_exchange_failure_names_only_the_exception_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed token exchange never echoes the request (it carries the
    client secret)."""
    sentinel_secret = "SENTINEL-SECRET-never-echoed"

    class FakeSecrets:
        def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
            return {"SecretString": sentinel_secret}

    def boom(request: Any, timeout: float = 10) -> Any:
        raise TimeoutError("connection timed out")

    monkeypatch.setenv("GALAXY_M2M_CLIENT_ID", "client-pm-m2m")
    monkeypatch.setenv("GALAXY_AUTH_TOKEN_ENDPOINT", "https://token.example.com/token")
    monkeypatch.setattr(m2m.urllib.request, "urlopen", boom)
    deps.set_secrets(FakeSecrets())
    m2m.reset_token_cache()
    with pytest.raises(RuntimeError) as excinfo:
        m2m.m2m_token_provider()()
    message = str(excinfo.value)
    assert sentinel_secret not in message
    assert "TimeoutError" in message  # the exception type only


def test_token_response_without_access_token_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeSecrets:
        def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
            return {"SecretString": "s"}

    class FakeResponse:
        def read(self) -> bytes:
            return json.dumps({"token_type": "Bearer"}).encode()

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            pass

    monkeypatch.setenv("GALAXY_M2M_CLIENT_ID", "client-pm-m2m")
    monkeypatch.setenv("GALAXY_AUTH_TOKEN_ENDPOINT", "https://token.example.com/token")
    monkeypatch.setattr(
        m2m.urllib.request, "urlopen", lambda request, timeout=10: FakeResponse()
    )
    deps.set_secrets(FakeSecrets())
    m2m.reset_token_cache()
    with pytest.raises(RuntimeError):
        m2m.m2m_token_provider()()
