"""Unit tests for the integration-hub M2M token provider (add-appointment-
flowback task 6.2; the hub's first event-production identity, D3).

Verbatim-shaped copy of the delivered ``project_management.m2m`` pattern —
the same tests as ``services/project-management/tests/test_m2m.py`` plus the
success leg (the cached client-credentials grant): the secret is read from
Secrets Manager at run time, the exchanged token is cached 55 min, and the
error paths never echo the request (it carries the client secret).
"""

from __future__ import annotations

import json
from typing import Any, Self

import pytest

from integration_hub import deps, m2m


class FakeSecrets:
    """Records the requested secret name; returns a sentinel value."""

    def __init__(self, value: str = "SENTINEL-SECRET-never-echoed") -> None:
        self.value = value
        self.requested: list[str] = []

    def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
        self.requested.append(SecretId)
        return {"SecretString": self.value}


class FakeResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return json.dumps(self._payload).encode()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        pass


@pytest.fixture(autouse=True)
def _reset_cache() -> Any:
    m2m.reset_token_cache()
    yield
    m2m.reset_token_cache()
    deps.set_secrets_client(None)  # never leak the fake into other tests


def test_missing_env_raises_without_secret_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The error path carries no secret detail (names only the requirement)."""
    monkeypatch.delenv("GALAXY_M2M_CLIENT_ID", raising=False)
    monkeypatch.delenv("GALAXY_AUTH_TOKEN_ENDPOINT", raising=False)
    with pytest.raises(RuntimeError) as excinfo:
        m2m.m2m_token_provider()()
    assert "GALAXY_M2M_CLIENT_ID" in str(excinfo.value)


def test_token_exchange_failure_names_only_the_exception_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed token exchange never echoes the request (it carries the
    client secret)."""
    sentinel_secret = "SENTINEL-SECRET-never-echoed"

    def boom(request: Any, timeout: float = 10) -> Any:
        raise TimeoutError("connection timed out")

    monkeypatch.setenv("GALAXY_M2M_CLIENT_ID", "client-hub-m2m")
    monkeypatch.setenv("GALAXY_AUTH_TOKEN_ENDPOINT", "https://token.example.com/token")
    monkeypatch.setattr(m2m.urllib.request, "urlopen", boom)
    deps.set_secrets_client(FakeSecrets(sentinel_secret))
    with pytest.raises(RuntimeError) as excinfo:
        m2m.m2m_token_provider()()
    message = str(excinfo.value)
    assert sentinel_secret not in message
    assert "TimeoutError" in message  # the exception type only


def test_token_response_without_access_token_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeSecretsNoToken:
        def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
            return {"SecretString": "s"}

    monkeypatch.setenv("GALAXY_M2M_CLIENT_ID", "client-hub-m2m")
    monkeypatch.setenv("GALAXY_AUTH_TOKEN_ENDPOINT", "https://token.example.com/token")
    monkeypatch.setattr(
        m2m.urllib.request,
        "urlopen",
        lambda request, timeout=10: FakeResponse({"token_type": "Bearer"}),
    )
    deps.set_secrets_client(FakeSecretsNoToken())
    with pytest.raises(RuntimeError):
        m2m.m2m_token_provider()()


def test_successful_exchange_reads_the_secret_and_caches_the_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The success leg: the client secret is read from the configured secret
    name at run time, the client-credentials grant carries it in the body,
    and the exchanged token is cached (the second call does not re-exchange)."""
    sentinel_secret = "SENTINEL-SECRET-never-echoed"
    secrets = FakeSecrets(sentinel_secret)
    exchanges: list[Any] = []

    def fake_urlopen(request: Any, timeout: float = 10) -> Any:
        exchanges.append(request)
        return FakeResponse({"access_token": "access-token-1"})

    monkeypatch.setenv("GALAXY_M2M_CLIENT_ID", "client-hub-m2m")
    monkeypatch.setenv("GALAXY_AUTH_TOKEN_ENDPOINT", "https://token.example.com/token")
    monkeypatch.setenv(
        "GALAXY_M2M_SECRET_NAME", "galaxy/dev/integration-hub/m2m-client-secret"
    )
    monkeypatch.setattr(m2m.urllib.request, "urlopen", fake_urlopen)
    deps.set_secrets_client(secrets)

    provider = m2m.m2m_token_provider()
    assert provider() == "access-token-1"
    assert provider() == "access-token-1"
    # One exchange only — the second call served from the 55-min cache.
    assert len(exchanges) == 1
    # The secret was read from the configured name (never hard-coded).
    assert secrets.requested == ["galaxy/dev/integration-hub/m2m-client-secret"]
    # The grant is the client-credentials form; the secret rides in the body
    # (and is never logged — the log line names no value).
    body = exchanges[0].data.decode()
    assert "grant_type=client_credentials" in body
    assert sentinel_secret in body  # the request carries it…
    # …but the token response is the only thing the provider returns.
    assert m2m.DEFAULT_M2M_SECRET_NAME == (
        "galaxy/dev/integration-hub/m2m-client-secret"
    )


def test_default_secret_name_is_the_dedicated_publisher_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without ``GALAXY_M2M_SECRET_NAME`` the delivered default applies (the
    stack provisions exactly this secret — design › Security and IAM)."""
    monkeypatch.delenv("GALAXY_M2M_SECRET_NAME", raising=False)
    assert m2m.m2m_secret_name() == ("galaxy/dev/integration-hub/m2m-client-secret")
