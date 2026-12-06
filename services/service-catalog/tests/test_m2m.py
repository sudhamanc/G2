"""The M2M token provider (task 5.2): exchange, cache window, secret hygiene."""

from __future__ import annotations

import io
import json
import logging
import urllib.parse
from collections.abc import Iterator
from typing import Any

import pytest

from service_catalog import deps, m2m

SECRET = "super-secret-client-value-9f3a"
TOKEN = "access-token-abc"
ENDPOINT = "https://auth.example/oauth2/token"


class FakeSecrets:
    def __init__(self) -> None:
        self.reads: list[str] = []

    def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
        self.reads.append(SecretId)
        return {"SecretString": SECRET}


class FakeResponse(io.BytesIO):
    """A urlopen response stand-in (BytesIO is already a context manager)."""


class Http:
    def __init__(self, body: Any = None, raises: Exception | None = None) -> None:
        self.body = (
            {"access_token": TOKEN, "expires_in": 3600} if body is None else body
        )
        self.raises = raises
        self.requests: list[Any] = []

    def __call__(self, request: Any, timeout: float = 0) -> FakeResponse:
        self.requests.append((request, timeout))
        if self.raises is not None:
            raise self.raises
        data = (
            self.body
            if isinstance(self.body, bytes)
            else json.dumps(self.body).encode()
        )
        return FakeResponse(data)


@pytest.fixture
def env(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[FakeSecrets, Http, list[float]]]:
    monkeypatch.setenv("GALAXY_M2M_CLIENT_ID", "client-sc")
    monkeypatch.setenv("GALAXY_AUTH_TOKEN_ENDPOINT", ENDPOINT)
    secrets, http, clock = FakeSecrets(), Http(), [1000.0]
    deps.set_secrets(secrets)
    monkeypatch.setattr(m2m, "_urlopen", http)
    monkeypatch.setattr(m2m, "_monotonic", lambda: clock[0])
    m2m.reset_token_cache()
    yield secrets, http, clock
    m2m.reset_token_cache()


def test_exchange_uses_client_credentials_with_the_service_catalog_secret(
    env: tuple[FakeSecrets, Http, list[float]],
) -> None:
    secrets, http, _ = env
    assert m2m.m2m_token_provider()() == TOKEN
    assert (
        secrets.reads
        == ["galaxy/dev/service-catalog/m2m-client-secret"]
        == [m2m.M2M_SECRET_NAME]
    )
    request, timeout = http.requests[0]
    assert (
        request.full_url == ENDPOINT
        and request.get_method() == "POST"
        and timeout == 10
    )
    form = urllib.parse.parse_qs(request.data.decode())
    assert form == {
        "grant_type": ["client_credentials"],
        "client_id": ["client-sc"],
        "client_secret": [SECRET],
    }
    assert request.get_header("Content-type") == "application/x-www-form-urlencoded"


def test_token_is_cached_for_55_minutes(
    env: tuple[FakeSecrets, Http, list[float]],
) -> None:
    secrets, http, clock = env
    get = m2m.m2m_token_provider()
    get()
    clock[0] += 55 * 60 - 1
    assert get() == TOKEN and len(http.requests) == 1 and len(secrets.reads) == 1
    clock[0] += 2  # past the window
    assert get() == TOKEN and len(http.requests) == 2 and len(secrets.reads) == 2


def test_the_secret_never_reaches_logs_or_return_values(
    env: tuple[FakeSecrets, Http, list[float]], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    token = m2m.m2m_token_provider()()
    assert SECRET not in token and SECRET not in caplog.text
    for record in caplog.records:
        assert SECRET not in record.getMessage() and SECRET not in repr(record.__dict__)


@pytest.mark.parametrize(
    "http",
    [
        Http(raises=OSError(f"connection reset while sending client_secret={SECRET}")),
        Http(raises=TimeoutError(SECRET)),
    ],
)
def test_exchange_failures_name_only_the_exception_type(
    env: tuple[FakeSecrets, Http, list[float]],
    monkeypatch: pytest.MonkeyPatch,
    http: Http,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(m2m, "_urlopen", http)
    with pytest.raises(RuntimeError) as ei:
        m2m.m2m_token_provider()()
    assert (
        SECRET not in str(ei.value)
        and SECRET not in repr(ei.value)
        and SECRET not in caplog.text
    )
    assert ei.value.__cause__ is None and ei.value.__context__ is None
    assert type(http.raises).__name__ in str(ei.value)


@pytest.mark.parametrize(
    "body", [{}, {"access_token": ""}, b"<html>", b"[1]", {"error": "invalid_client"}]
)
def test_a_response_without_a_token_is_an_error_and_is_not_cached(
    env: tuple[FakeSecrets, Http, list[float]],
    monkeypatch: pytest.MonkeyPatch,
    body: Any,
) -> None:
    monkeypatch.setattr(m2m, "_urlopen", Http(body=body))
    with pytest.raises(RuntimeError, match="no access_token") as ei:
        m2m.m2m_token_provider()()
    assert SECRET not in str(ei.value)
    monkeypatch.setattr(m2m, "_urlopen", Http())
    assert m2m.m2m_token_provider()() == TOKEN  # nothing bad was cached


def test_missing_configuration_fails_fast_without_reading_the_secret(
    env: tuple[FakeSecrets, Http, list[float]], monkeypatch: pytest.MonkeyPatch
) -> None:
    secrets, http, _ = env
    monkeypatch.delenv("GALAXY_M2M_CLIENT_ID")
    with pytest.raises(RuntimeError, match="GALAXY_M2M_CLIENT_ID"):
        m2m.m2m_token_provider()()
    assert secrets.reads == [] and http.requests == []


def test_default_publisher_is_built_only_when_the_hub_url_is_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deps.set_publisher(None)
    monkeypatch.delenv("GALAXY_HUB_PUBLISH_URL", raising=False)
    assert deps.get_publisher() is None
    monkeypatch.setenv("GALAXY_HUB_PUBLISH_URL", "https://hub.example/publish")
    publisher = deps.get_publisher()
    assert publisher is not None and deps.get_publisher() is publisher  # memoized
