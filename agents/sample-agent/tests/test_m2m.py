"""Runtime M2M client-credentials token provider (task 2.2).

Covers design › Profile resolution to LiteLLM › M2M token and threat-model
S-3 / I-2: the client-credentials request shape with the runtime secret path,
the 55-minute in-memory token reuse, the type-only error path (no secret or
request body in the error text) and the sentinel check over logs and return
values.
"""

from __future__ import annotations

import io
import json
import logging
import urllib.parse
from collections.abc import Iterator
from typing import Any

import pytest

SECRET = "runtime-m2m-client-secret-sentinel"
TOKEN = "runtime-m2m-access-token"
TOKEN_TWO = "runtime-m2m-access-token-two"
ENDPOINT = "https://auth.example/oauth2/token"
SECRET_PATH = "galaxy/dev/agent-runtime/m2m-client-secret"


def _m2m() -> Any:
    from galaxy_sample_agent.runtime import m2m

    return m2m


class FakeResponse(io.BytesIO):
    """A urlopen response stand-in (BytesIO is already a context manager)."""


class FakeSecretReader:
    def __init__(self, secret: str = SECRET, raises: Exception | None = None) -> None:
        self.secret = secret
        self.raises = raises
        self.reads: list[str] = []

    def __call__(self, reference: str) -> str:
        self.reads.append(reference)
        if self.raises is not None:
            raise self.raises
        return self.secret


class FakeUrlOpen:
    def __init__(
        self,
        bodies: list[Any] | None = None,
        raises: Exception | None = None,
    ) -> None:
        self.bodies = (
            bodies
            if bodies is not None
            else [{"access_token": TOKEN, "expires_in": 3600}]
        )
        self.raises = raises
        self.requests: list[tuple[Any, float]] = []

    def __call__(self, request: Any, timeout: float = 0.0) -> FakeResponse:
        self.requests.append((request, timeout))
        if self.raises is not None:
            raise self.raises
        index = min(len(self.requests) - 1, len(self.bodies) - 1)
        body = self.bodies[index]
        if isinstance(body, bytes):
            data = body
        elif isinstance(body, dict):
            data = json.dumps(body).encode("utf-8")
        else:
            data = str(body).encode("utf-8")
        return FakeResponse(data)


def _provider(
    m2m: Any,
    *,
    secrets: FakeSecretReader | None = None,
    http: FakeUrlOpen | None = None,
    clock: list[float] | None = None,
) -> tuple[Any, FakeSecretReader, FakeUrlOpen, list[float]]:
    secrets = secrets if secrets is not None else FakeSecretReader()
    http = http if http is not None else FakeUrlOpen()
    clock = clock if clock is not None else [1_000.0]
    provider = m2m.M2MTokenProvider(
        secret_reader=secrets, urlopen=http, monotonic=lambda: clock[0]
    )
    return provider, secrets, http, clock


@pytest.fixture(autouse=True)
def _environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("GALAXY_M2M_CLIENT_ID", "runtime-client-id")
    monkeypatch.setenv("GALAXY_AUTH_TOKEN_ENDPOINT", ENDPOINT)
    monkeypatch.setenv("GALAXY_M2M_SECRET_NAME", SECRET_PATH)
    yield


def test_m2m__token_exchange_uses_client_credentials_with_the_runtime_secret_path() -> (
    None
):
    m2m = _m2m()
    provider, secrets, http, _ = _provider(m2m)

    assert provider.token() == TOKEN

    assert secrets.reads == [SECRET_PATH] == [m2m.M2M_SECRET_NAME]
    assert m2m.M2M_SECRET_NAME == "galaxy/dev/agent-runtime/m2m-client-secret"
    assert m2m.TOKEN_TTL_SECONDS == 55 * 60

    request, timeout = http.requests[0]
    assert request.full_url == ENDPOINT
    assert request.get_method() == "POST"
    assert timeout == 10
    assert request.get_header("Content-type") == "application/x-www-form-urlencoded"
    form = urllib.parse.parse_qs(request.data.decode("utf-8"))
    assert form == {
        "grant_type": ["client_credentials"],
        "client_id": ["runtime-client-id"],
        "client_secret": [SECRET],
    }


def test_m2m__secret_name_is_read_from_environment_with_a_runtime_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    m2m = _m2m()
    provider, secrets, _http, _ = _provider(m2m)
    monkeypatch.setenv("GALAXY_M2M_SECRET_NAME", "galaxy/dev/custom/m2m-secret")

    provider.token()

    assert secrets.reads == ["galaxy/dev/custom/m2m-secret"]

    monkeypatch.delenv("GALAXY_M2M_SECRET_NAME")
    provider, secrets, _http, _ = _provider(m2m)
    provider.token()
    assert secrets.reads == [SECRET_PATH]


def test_m2m__token_is_reused_for_55_minutes_and_refetched_after() -> None:
    m2m = _m2m()
    http = FakeUrlOpen(
        bodies=[
            {"access_token": TOKEN, "expires_in": 3600},
            {"access_token": TOKEN_TWO, "expires_in": 3600},
        ]
    )
    clock = [1_000.0]
    provider, secrets, http, _ = _provider(m2m, http=http, clock=clock)

    assert provider.token() == TOKEN
    assert len(http.requests) == 1
    assert len(secrets.reads) == 1

    clock[0] += 55 * 60 - 1
    assert provider.token() == TOKEN
    assert len(http.requests) == 1
    assert len(secrets.reads) == 1

    clock[0] += 2  # past the 55-minute window
    assert provider.token() == TOKEN_TWO
    assert len(http.requests) == 2
    assert len(secrets.reads) == 2


@pytest.mark.parametrize(
    "failure",
    [
        OSError(f"connection reset while sending client_secret={SECRET}"),
        TimeoutError(SECRET),
    ],
)
def test_m2m__exchange_failure_names_only_the_exception_type(
    failure: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    m2m = _m2m()
    http = FakeUrlOpen(raises=failure)
    provider, _secrets, _http, _ = _provider(m2m, http=http)

    with pytest.raises(m2m.M2MTokenError) as exc_info:
        provider.token()

    message = str(exc_info.value)
    assert "M2M token exchange failed" in message
    assert type(failure).__name__ in message
    assert SECRET not in message
    assert SECRET not in repr(exc_info.value)
    assert SECRET not in caplog.text
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    for record in caplog.records:
        assert SECRET not in record.getMessage()
        assert SECRET not in repr(record.__dict__)


def test_m2m__secret_read_failure_names_only_the_exception_type(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    m2m = _m2m()
    secrets = FakeSecretReader(raises=RuntimeError(f"boom client_secret={SECRET}"))
    http = FakeUrlOpen()
    provider, secrets, http, _ = _provider(m2m, secrets=secrets, http=http)

    with pytest.raises(m2m.M2MTokenError) as exc_info:
        provider.token()

    assert "RuntimeError" in str(exc_info.value)
    assert SECRET not in str(exc_info.value)
    assert SECRET not in repr(exc_info.value)
    assert SECRET not in caplog.text
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert http.requests == []


@pytest.mark.parametrize(
    "body",
    [{}, {"access_token": ""}, b"<html>", b"[1]", {"error": "invalid_client"}],
)
def test_m2m__response_without_an_access_token_is_not_cached(body: Any) -> None:
    m2m = _m2m()
    http = FakeUrlOpen(bodies=[body, {"access_token": TOKEN}])
    provider, _secrets, http, _ = _provider(m2m, http=http)

    with pytest.raises(m2m.M2MTokenError, match="no access_token") as exc_info:
        provider.token()
    assert SECRET not in str(exc_info.value)

    assert provider.token() == TOKEN
    assert len(http.requests) == 2


@pytest.mark.parametrize(
    "missing", ["GALAXY_M2M_CLIENT_ID", "GALAXY_AUTH_TOKEN_ENDPOINT"]
)
def test_m2m__missing_configuration_fails_before_reading_the_secret(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    monkeypatch.delenv(missing)
    m2m = _m2m()
    provider, secrets, http, _ = _provider(m2m)

    with pytest.raises(m2m.M2MTokenError, match=missing) as exc_info:
        provider.token()

    assert SECRET not in str(exc_info.value)
    assert secrets.reads == []
    assert http.requests == []


def test_m2m__token_and_secret_never_reach_logs_or_return_values(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    m2m = _m2m()
    provider, _secrets, _http, _ = _provider(m2m)

    token = provider.token()

    assert token == TOKEN
    assert SECRET not in token
    assert SECRET not in caplog.text
    assert TOKEN not in caplog.text
    for record in caplog.records:
        assert SECRET not in record.getMessage()
        assert TOKEN not in record.getMessage()
        assert SECRET not in repr(record.__dict__)
        assert TOKEN not in repr(record.__dict__)


def test_m2m__module_level_provider_is_a_callable_and_resets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    m2m = _m2m()
    monkeypatch.delenv("GALAXY_M2M_CLIENT_ID")
    m2m.reset_token_cache()

    provider = m2m.m2m_token_provider()
    assert callable(provider) is True
    with pytest.raises(m2m.M2MTokenError, match="GALAXY_M2M_CLIENT_ID"):
        provider()
    with pytest.raises(m2m.M2MTokenError, match="GALAXY_M2M_CLIENT_ID"):
        m2m.get_m2m_token()
    m2m.reset_token_cache()
