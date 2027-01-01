"""LiteLLM model construction from the resolved profile and the one-hop fallback (task 2.3).

Covers design › Profile resolution to LiteLLM › LiteLLM mapping and fallback
loop and threat-model T-6 / D-4 / I-3, advisories A-2 and A-8, VI-3:

* the profile -> LiteLLM model-string mapping table (including ``/``-containing
  model ids and the three provider aliases);
* ``api_base`` / ``timeout`` / ``max_tokens`` wiring and a fresh model per
  request (never cached);
* both auth types with the client secret never passed to LiteLLM or logged;
* the ``baseUrl`` / ``tokenUrl`` resolve-and-reject validation matrix (http,
  userinfo, loopback, link-local, private, metadata, 6to4, IPv4-mapped) with
  zero provider calls;
* the one-hop fallback on timeout / 429 / 5xx only, no fallback on
  401 / 400 / ``BadRequestError``, and an unresolvable fallback carrying both
  reasons with zero fallback calls;
* the ``model_fallback_used`` log record and the ``ModelFallbackUsed`` /
  ``ModelFallbackFailed`` EMF metrics;
* no provider, base URL or model id literal in the agent configuration;
* the installed ADK ``LiteLlm`` constructor kwargs pass-through (VI-3).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator, Mapping
from typing import Any

import httpx
import openai
import pytest
from aws_lambda_powertools import Metrics
from aws_lambda_powertools.metrics.base import PowertoolsUserWarning
from litellm.exceptions import (
    APIConnectionError,
    APIError,
    AuthenticationError,
    BadGatewayError,
    BadRequestError,
    ContextWindowExceededError,
    InternalServerError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
    ServiceUnavailableError,
    Timeout,
)

from galaxy_sample_agent.runtime import model as model_module
from galaxy_sample_agent.runtime import profile, secrets_cache

SECRET_ARN = (
    "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-anthropic-d4e5f6"
)
SECRET = "test-secret-value"
CLIENT_SECRET = "test-client-secret-value"
ACCESS_TOKEN = "test-access-token-value"
REFRESHED_TOKEN = "test-refreshed-access-token"
CORRELATION = "corr-123"
AGENT = "sample-agent"
BASE_URL = "https://api.anthropic.com"
PUBLIC_IP = "93.184.216.34"
GAI_ERROR = "hostname does not resolve"


class FakeResolver:
    """``socket.getaddrinfo``-shaped resolver returning canned addresses."""

    def __init__(
        self,
        addresses: Mapping[str, list[str]] | None = None,
        raises: Exception | None = None,
    ) -> None:
        self.addresses: dict[str, list[str]] = dict(addresses or {})
        self.raises = raises
        self.calls: list[tuple[str, int]] = []

    def __call__(self, host: str, port: int) -> list[tuple[Any, ...]]:
        self.calls.append((host, port))
        if self.raises is not None:
            raise self.raises
        ips = self.addresses.get(host, [PUBLIC_IP])
        return [(2, 1, 6, "", (ip, port)) for ip in ips]


class FakeSecretReader:
    def __init__(self, values: Mapping[str, str]) -> None:
        self.values = dict(values)
        self.reads: list[str] = []

    def __call__(self, reference: str) -> str:
        self.reads.append(reference)
        return self.values[reference]


class RecordingLiteLlm:
    """Stand-in for ADK's ``LiteLlm`` recording the constructor kwargs."""

    def __init__(self, model: str, **kwargs: Any) -> None:
        self.model = model
        self.kwargs = dict(kwargs)

    def __repr__(self) -> str:
        return f"RecordingLiteLlm(model={self.model!r})"


def _recording_litellm(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Replace ``model.LiteLlm`` with a recording factory; return the call log."""
    created: list[dict[str, Any]] = []

    def factory(model: str, **kwargs: Any) -> RecordingLiteLlm:
        instance = RecordingLiteLlm(model, **kwargs)
        created.append(
            {"model": model, "kwargs": instance.kwargs, "instance": instance}
        )
        return instance

    monkeypatch.setattr(model_module, "LiteLlm", factory)
    return created


class RecordingMetrics:
    """Powertools Metrics stand-in recording dimensions and metric calls."""

    def __init__(self) -> None:
        self.dimensions: dict[str, str] = {}
        self.calls: list[tuple[str, str, float, dict[str, str]]] = []
        self.clears = 0
        self.flushes = 0

    def add_dimension(self, name: str, value: str) -> None:
        self.dimensions[name] = value

    def add_metric(self, name: str, unit: str, value: float) -> None:
        self.calls.append((name, unit, value, dict(self.dimensions)))

    def flush_metrics(self) -> None:
        self.flushes += 1

    def clear_metrics(self) -> None:
        self.dimensions.clear()
        self.clears += 1

    def count(self, name: str) -> float:
        return sum(
            value for metric, _unit, value, _dims in self.calls if metric == name
        )

    def by_name(self, name: str) -> list[dict[str, Any]]:
        return [
            {"unit": unit, "value": value, "dimensions": dims}
            for metric, unit, value, dims in self.calls
            if metric == name
        ]


class _LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def metrics(monkeypatch: pytest.MonkeyPatch) -> RecordingMetrics:
    recorder = RecordingMetrics()
    monkeypatch.setattr(model_module, "_metrics", recorder)
    return recorder


@pytest.fixture
def log_capture() -> Iterator[_LogCapture]:
    capture = _LogCapture()
    model_module._logger.addHandler(capture)
    try:
        yield capture
    finally:
        model_module._logger.removeHandler(capture)  # type: ignore[attr-defined]


@pytest.fixture(autouse=True)
def _reset_oauth_cache() -> Iterator[None]:
    model_module.reset_oauth_token_cache()
    yield
    model_module.reset_oauth_token_cache()


class FakeClock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeTokenTransport:
    """OAuth token endpoint double: records requests, returns a canned response."""

    def __init__(
        self,
        payload: Any = None,
        status: int = 200,
        raises: Exception | None = None,
        body: str | None = None,
    ) -> None:
        if payload is None:
            payload = {"access_token": ACCESS_TOKEN, "expires_in": 3600}
        self.payload = payload
        self.status = status
        self.raises = raises
        self.body = body
        self.requests: list[dict[str, Any]] = []

    def __call__(
        self,
        url: str,
        headers: Mapping[str, str],
        form: Mapping[str, str],
        timeout_s: float,
    ) -> Any:
        self.requests.append(
            {
                "url": url,
                "headers": dict(headers),
                "form": dict(form),
                "timeout_s": timeout_s,
            }
        )
        if self.raises is not None:
            raise self.raises
        rendered = self.body if self.body is not None else json.dumps(self.payload)
        return model_module.TokenEndpointResponse(status=self.status, body=rendered)


def _resolved(**overrides: Any) -> profile.ResolvedProfile:
    values: dict[str, Any] = {
        "profileName": "fast",
        "provider": "anthropic",
        "baseUrl": BASE_URL,
        "modelId": "claude-3-5-haiku-20241022",
        "authType": "apiKey",
        "secretReference": SECRET_ARN,
        "timeoutSeconds": 30,
        "maxTokens": 2048,
        "fallbackProfileName": None,
    }
    values.update(overrides)
    return profile.ResolvedProfile(**values)


def _readers() -> FakeSecretReader:
    return FakeSecretReader({SECRET_ARN: SECRET})


@pytest.mark.parametrize(
    ("provider", "model_id", "expected"),
    [
        (
            "anthropic",
            "claude-3-5-haiku-20241022",
            "anthropic/claude-3-5-haiku-20241022",
        ),
        ("openai", "gpt-4o", "openai/gpt-4o"),
        ("google", "gemini-1.5-pro", "gemini/gemini-1.5-pro"),
        ("vertex", "gemini-1.5-pro", "vertex_ai/gemini-1.5-pro"),
        ("azure_openai", "gpt-4o-deployment", "azure/gpt-4o-deployment"),
        ("vertex_ai", "gemini-1.5-pro", "vertex_ai/gemini-1.5-pro"),
        ("bedrock", "amazon.nova-pro-v1:0", "bedrock/amazon.nova-pro-v1:0"),
        ("OpenAI", "gpt-4o-mini", "openai/gpt-4o-mini"),
        ("openai", "openai/gpt-4o", "openai/gpt-4o"),
        (
            "vllm",
            "meta-llama/Llama-3.1-8B-Instruct",
            "meta-llama/Llama-3.1-8B-Instruct",
        ),
        ("azure_openai", "azure/gpt-4.1", "azure/gpt-4.1"),
    ],
    ids=[
        "anthropic",
        "openai",
        "google-alias",
        "vertex-alias",
        "azure-openai-alias",
        "vertex-ai-identity",
        "bedrock",
        "provider-lowercased",
        "slash-id-verbatim",
        "vendor-slash-id-verbatim",
        "alias-with-slash-id-verbatim",
    ],
)
def test_model__profile_to_model_string_mapping_table(
    provider: str, model_id: str, expected: str
) -> None:
    assert model_module.model_string(provider, model_id) == expected


def test_model__provider_aliases_pin_the_design_table() -> None:
    assert model_module.PROVIDER_ALIASES == {
        "google": "gemini",
        "vertex": "vertex_ai",
        "azure_openai": "azure",
    }


def _build(
    resolved: profile.ResolvedProfile,
    *,
    reader: FakeSecretReader | None = None,
    resolver: FakeResolver | None = None,
    token_transport: FakeTokenTransport | None = None,
    clock: FakeClock | None = None,
) -> Any:
    return model_module.build_model(
        resolved,
        secrets_reader=reader if reader is not None else _readers(),
        resolver=resolver if resolver is not None else FakeResolver(),
        token_transport=token_transport,
        clock=clock if clock is not None else FakeClock(),
    )


def test_model__build_wires_api_base_timeout_max_tokens_and_never_caches_the_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = _recording_litellm(monkeypatch)
    reader = _readers()

    first = _build(_resolved(), reader=reader)
    second = _build(_resolved(), reader=reader)

    assert len(created) == 2
    assert created[0]["model"] == "anthropic/claude-3-5-haiku-20241022"
    assert created[0]["kwargs"] == {
        "api_base": BASE_URL,
        "api_key": SECRET,
        "timeout": 30,
        "max_tokens": 2048,
    }
    assert created[1]["kwargs"] == created[0]["kwargs"]
    assert first is not second
    assert reader.reads == [SECRET_ARN, SECRET_ARN]


@pytest.mark.parametrize(
    ("timeout_seconds", "max_tokens"),
    [(12, 512), (120, 8192)],
    ids=["small", "large"],
)
def test_model__timeout_and_max_tokens_follow_the_resolved_profile(
    monkeypatch: pytest.MonkeyPatch, timeout_seconds: int, max_tokens: int
) -> None:
    created = _recording_litellm(monkeypatch)

    _build(_resolved(timeoutSeconds=timeout_seconds, maxTokens=max_tokens))

    assert created[0]["kwargs"]["timeout"] == timeout_seconds
    assert created[0]["kwargs"]["max_tokens"] == max_tokens


@pytest.mark.parametrize(
    ("secret", "expected_api_key"),
    [
        (SECRET, SECRET),
        (json.dumps({"apiKey": "json-api-key-value"}), "json-api-key-value"),
        (
            json.dumps({"api_key": "json-snake-api-key-value"}),
            "json-snake-api-key-value",
        ),
        (json.dumps({"apiKey": "camel", "api_key": "snake"}), "camel"),
    ],
    ids=["raw-string", "json-apiKey", "json-api_key", "json-apiKey-precedence"],
)
def test_model__api_key_credential_accepts_a_raw_string_or_a_json_object(
    monkeypatch: pytest.MonkeyPatch, secret: str, expected_api_key: str
) -> None:
    created = _recording_litellm(monkeypatch)
    reader = FakeSecretReader({SECRET_ARN: secret})

    _build(_resolved(authType="apiKey"), reader=reader)

    assert created[0]["kwargs"]["api_key"] == expected_api_key


@pytest.mark.parametrize(
    "secret",
    [
        json.dumps({"foo": "bar"}),
        json.dumps({"apiKey": ""}),
        json.dumps({"apiKey": 123}),
        json.dumps(["not", "an", "object"]),
        json.dumps({"api_key": ""}),
    ],
    ids=[
        "missing-key",
        "empty-apiKey",
        "non-string-apiKey",
        "json-array",
        "empty-api_key",
    ],
)
def test_model__malformed_api_key_secret_is_a_configuration_error_with_zero_calls(
    monkeypatch: pytest.MonkeyPatch, secret: str
) -> None:
    created = _recording_litellm(monkeypatch)
    reader = FakeSecretReader({SECRET_ARN: secret})

    with pytest.raises(profile.ConfigurationError) as exc_info:
        _build(_resolved(authType="apiKey"), reader=reader)

    assert exc_info.value.code == "ModelProviderConfigError"
    assert "fast" in str(exc_info.value)
    assert secret not in str(exc_info.value)
    assert SECRET not in str(exc_info.value)
    assert created == []


@pytest.mark.parametrize(
    ("failure", "expected_code"),
    [
        (
            secrets_cache.SecretFetchError("SecretReferenceMissing", SECRET_ARN),
            "SecretReferenceMissing",
        ),
        (
            secrets_cache.SecretFetchError("SecretStoreUnavailable", SECRET_ARN),
            "SecretStoreUnavailable",
        ),
        (RuntimeError(f"store failure carrying {SECRET}"), "SecretStoreUnavailable"),
    ],
    ids=["missing-reference", "store-unavailable", "unexpected-store-error"],
)
def test_model__secret_fetch_failure_maps_to_the_named_configuration_error(
    monkeypatch: pytest.MonkeyPatch, failure: Exception, expected_code: str
) -> None:
    created = _recording_litellm(monkeypatch)

    class RaisingReader:
        def __call__(self, reference: str) -> str:
            raise failure

    with pytest.raises(profile.ConfigurationError) as exc_info:
        model_module.build_model(
            _resolved(),
            secrets_reader=RaisingReader(),
            resolver=FakeResolver(),
            clock=FakeClock(),
        )

    assert exc_info.value.code == expected_code
    assert "fast" in str(exc_info.value)
    assert SECRET_ARN in str(exc_info.value)
    assert SECRET not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert created == []


def test_model__unknown_auth_type_is_a_configuration_error_with_zero_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = _recording_litellm(monkeypatch)
    reader = FakeSecretReader({SECRET_ARN: SECRET})

    with pytest.raises(profile.ConfigurationError) as exc_info:
        _build(_resolved(authType="mutualTls"), reader=reader)

    assert exc_info.value.code == "ModelProviderConfigError"
    assert "fast" in str(exc_info.value)
    assert SECRET not in str(exc_info.value)
    assert reader.reads == []
    assert created == []


_BAD_URLS: list[tuple[str, dict[str, list[str]], Exception | None]] = [
    ("http://api.anthropic.com", {}, None),
    ("ftp://api.anthropic.com", {}, None),
    ("api.anthropic.com", {}, None),
    ("https://user:pass@api.anthropic.com", {}, None),
    ("https://user@api.anthropic.com", {}, None),
    ("https://", {}, None),
    ("https://api.anthropic.com:notaport", {}, None),
    ("https://api.anthropic.com:70000", {}, None),
    ("https://127.0.0.1", {}, None),
    ("https://127.0.0.1:8443/v1", {}, None),
    ("https://[::1]", {}, None),
    ("https://10.0.0.5", {}, None),
    ("https://192.168.1.10", {}, None),
    ("https://172.16.0.9", {}, None),
    ("https://169.254.169.254/latest/meta-data", {}, None),
    ("https://[fe80::1]", {}, None),
    ("https://[2002:7f00:1::]", {}, None),
    ("https://[::ffff:127.0.0.1]", {}, None),
    ("https://[::ffff:10.0.0.1]", {}, None),
    ("https://[fc00::1]", {}, None),
    ("https://[::]", {}, None),
    ("https://[ff02::1]", {}, None),
    (
        "https://metadata.google.internal",
        {"metadata.google.internal": ["169.254.169.254"]},
        None,
    ),
    ("https://internal.example", {"internal.example": ["10.1.2.3"]}, None),
    ("https://loopback.example", {"loopback.example": ["127.0.0.1"]}, None),
    ("https://mixed.example", {"mixed.example": [PUBLIC_IP, "127.0.0.1"]}, None),
    ("https://noaddr.example", {"noaddr.example": []}, None),
    ("https://unresolvable.example", {}, OSError(GAI_ERROR)),
]


@pytest.mark.parametrize(
    ("url", "addresses", "raises"),
    _BAD_URLS,
    ids=[
        "http",
        "ftp",
        "no-scheme",
        "userinfo-password",
        "userinfo-user",
        "no-host",
        "port-not-a-number",
        "port-out-of-range",
        "loopback-v4",
        "loopback-v4-with-port",
        "loopback-v6",
        "private-10",
        "private-192",
        "private-172",
        "metadata-link-local",
        "link-local-v6",
        "6to4",
        "ipv4-mapped-loopback",
        "ipv4-mapped-private",
        "unique-local-v6",
        "unspecified-v6",
        "multicast-v6",
        "hostname-metadata",
        "hostname-private",
        "hostname-loopback",
        "hostname-mixed-one-bad",
        "hostname-no-addresses",
        "hostname-unresolvable",
    ],
)
def test_model__provider_url_validation_rejects_the_ssrf_matrix(
    url: str, addresses: Mapping[str, list[str]], raises: Exception | None
) -> None:
    resolver = FakeResolver(addresses, raises=raises)

    with pytest.raises(profile.ConfigurationError) as exc_info:
        model_module.validate_provider_url(
            url, field="baseUrl", profile_name="fast", resolver=resolver
        )

    message = str(exc_info.value)
    assert exc_info.value.code == "ModelProviderConfigError"
    assert "fast" in message
    assert "baseUrl" in message
    assert "127.0.0.1" not in message
    assert "10.0.0.5" not in message
    assert "169.254.169.254" not in message
    assert "http" not in message.replace("https", "")
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None


def test_model__provider_url_validation_accepts_a_public_hostname_and_records_the_resolved_port() -> (
    None
):
    resolver = FakeResolver()

    model_module.validate_provider_url(
        "https://api.anthropic.com",
        field="baseUrl",
        profile_name="fast",
        resolver=resolver,
    )
    model_module.validate_provider_url(
        "https://api.anthropic.com:8443/v1",
        field="baseUrl",
        profile_name="fast",
        resolver=resolver,
    )

    assert resolver.calls == [("api.anthropic.com", 443), ("api.anthropic.com", 8443)]


def test_model__provider_url_validation_rejects_a_literal_ip_without_resolving() -> (
    None
):
    resolver = FakeResolver()

    model_module.validate_provider_url(
        "https://93.184.216.34", field="baseUrl", profile_name="fast", resolver=resolver
    )
    with pytest.raises(profile.ConfigurationError):
        model_module.validate_provider_url(
            "https://127.0.0.1", field="baseUrl", profile_name="fast", resolver=resolver
        )

    assert resolver.calls == []


@pytest.mark.parametrize(
    ("base_url", "addresses"),
    [
        ("http://api.anthropic.com", {}),
        ("https://user:pass@api.anthropic.com", {}),
        ("https://127.0.0.1", {}),
        ("https://169.254.169.254", {}),
        ("https://internal.example", {"internal.example": ["10.1.2.3"]}),
        (
            "https://metadata.google.internal",
            {"metadata.google.internal": ["169.254.169.254"]},
        ),
    ],
    ids=[
        "http",
        "userinfo",
        "loopback",
        "metadata-literal",
        "private-host",
        "metadata-host",
    ],
)
def test_model__build_rejects_an_invalid_base_url_with_zero_provider_calls(
    monkeypatch: pytest.MonkeyPatch, base_url: str, addresses: Mapping[str, list[str]]
) -> None:
    created = _recording_litellm(monkeypatch)
    reader = FakeSecretReader({SECRET_ARN: SECRET})

    with pytest.raises(profile.ConfigurationError) as exc_info:
        model_module.build_model(
            _resolved(baseUrl=base_url),
            secrets_reader=reader,
            resolver=FakeResolver(addresses),
            clock=FakeClock(),
        )

    assert exc_info.value.code == "ModelProviderConfigError"
    assert "fast" in str(exc_info.value)
    assert "baseUrl" in str(exc_info.value)
    assert SECRET not in str(exc_info.value)
    assert created == []
    assert reader.reads == []


def _oauth_secret(
    *, token_url: str | None = None, include_scope: bool = False, **extra: Any
) -> str:
    payload: dict[str, Any] = {
        "clientId": "sample-agent-client",
        "clientSecret": CLIENT_SECRET,
        "tokenUrl": token_url if token_url is not None else f"{BASE_URL}/oauth/token",
    }
    if include_scope:
        payload["scope"] = "model:invoke"
    payload.update(extra)
    return json.dumps(payload)


def _oauth_profile(**overrides: Any) -> profile.ResolvedProfile:
    values: dict[str, Any] = {
        "authType": "oauth2ClientCredentials",
        "secretReference": SECRET_ARN,
    }
    values.update(overrides)
    return _resolved(**values)


def test_model__oauth2_client_credentials_exchange_and_cache_until_expiry_minus_60(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = _recording_litellm(monkeypatch)
    reader = FakeSecretReader({SECRET_ARN: _oauth_secret(include_scope=True)})
    transport = FakeTokenTransport()
    clock = FakeClock(1_000.0)

    _build(
        _oauth_profile(),
        reader=reader,
        token_transport=transport,
        clock=clock,
    )

    assert len(transport.requests) == 1
    request = transport.requests[0]
    assert request["url"] == f"{BASE_URL}/oauth/token"
    assert request["form"] == {
        "grant_type": "client_credentials",
        "client_id": "sample-agent-client",
        "client_secret": CLIENT_SECRET,
        "scope": "model:invoke",
    }
    assert request["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
    assert request["headers"]["Accept"] == "application/json"
    assert request["timeout_s"] == model_module.OAUTH_TOKEN_TIMEOUT_SECONDS == 10.0

    assert created[0]["kwargs"]["api_key"] == ACCESS_TOKEN
    assert CLIENT_SECRET not in json.dumps(
        {k: v for k, v in created[0]["kwargs"].items() if k != "api_key"}
    )
    assert CLIENT_SECRET not in repr(created[0]["instance"])
    assert CLIENT_SECRET not in str(created[0]["instance"].kwargs)

    # Inside the cached window (expires_in 3600 -> reuse until 3540 s later)
    # no second exchange happens.
    clock.now = 1_000.0 + 3_539.9
    _build(_oauth_profile(), reader=reader, token_transport=transport, clock=clock)
    assert len(transport.requests) == 1
    assert created[1]["kwargs"]["api_key"] == ACCESS_TOKEN

    # At expires_in - 60 the cached token is expired and a new exchange runs.
    transport.payload = {"access_token": REFRESHED_TOKEN, "expires_in": 3600}
    clock.now = 1_000.0 + 3_540.0
    _build(_oauth_profile(), reader=reader, token_transport=transport, clock=clock)
    assert len(transport.requests) == 2
    assert created[2]["kwargs"]["api_key"] == REFRESHED_TOKEN


def test_model__oauth2_without_a_scope_omits_the_scope_parameter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _recording_litellm(monkeypatch)
    reader = FakeSecretReader({SECRET_ARN: _oauth_secret()})
    transport = FakeTokenTransport()

    _build(
        _oauth_profile(), reader=reader, token_transport=transport, clock=FakeClock()
    )

    assert "scope" not in transport.requests[0]["form"]


def test_model__oauth2_short_lived_token_is_not_reused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = _recording_litellm(monkeypatch)
    reader = FakeSecretReader({SECRET_ARN: _oauth_secret()})
    transport = FakeTokenTransport({"access_token": ACCESS_TOKEN, "expires_in": 30})
    clock = FakeClock(1_000.0)

    _build(_oauth_profile(), reader=reader, token_transport=transport, clock=clock)
    transport.payload = {"access_token": REFRESHED_TOKEN, "expires_in": 30}
    _build(_oauth_profile(), reader=reader, token_transport=transport, clock=clock)

    assert len(transport.requests) == 2
    assert created[1]["kwargs"]["api_key"] == REFRESHED_TOKEN


def test_model__allowed_auth_hosts_pins_the_auth_host_allowlist() -> None:
    assert "login.microsoftonline.com" in model_module.ALLOWED_AUTH_HOSTS
    assert "accounts.google.com" in model_module.ALLOWED_AUTH_HOSTS
    assert isinstance(model_module.ALLOWED_AUTH_HOSTS, frozenset)


@pytest.mark.parametrize(
    ("token_url", "addresses", "extra_hosts"),
    [
        ("https://token.evil.example/oauth/token", {}, ()),
        ("https://evil.example/oauth/token", {"evil.example": ["127.0.0.1"]}, ()),
        ("https://127.0.0.1/oauth/token", {}, ()),
        ("https://169.254.169.254/oauth/token", {}, ()),
        ("https://10.0.0.5/oauth/token", {}, ()),
        ("http://api.anthropic.com/oauth/token", {}, ()),
        ("https://user:pass@api.anthropic.com/oauth/token", {}, ()),
    ],
    ids=[
        "other-host",
        "resolves-to-loopback",
        "loopback-literal",
        "metadata-literal",
        "private-literal",
        "http",
        "userinfo",
    ],
)
def test_model__oauth2_token_url_host_must_match_base_url_or_auth_allowlist(
    monkeypatch: pytest.MonkeyPatch,
    token_url: str,
    addresses: Mapping[str, list[str]],
    extra_hosts: tuple[str, ...],
) -> None:
    created = _recording_litellm(monkeypatch)
    reader = FakeSecretReader({SECRET_ARN: _oauth_secret(token_url=token_url)})
    transport = FakeTokenTransport()

    with pytest.raises(profile.ConfigurationError) as exc_info:
        model_module.build_model(
            _oauth_profile(),
            secrets_reader=reader,
            resolver=FakeResolver(addresses),
            token_transport=transport,
            clock=FakeClock(),
            extra_allowed_auth_hosts=extra_hosts,
        )

    message = str(exc_info.value)
    assert exc_info.value.code == "ModelProviderConfigError"
    assert "fast" in message
    assert "tokenUrl" in message
    assert CLIENT_SECRET not in message
    assert "127.0.0.1" not in message
    assert "169.254.169.254" not in message
    assert "http" not in message.replace("https", "")
    assert transport.requests == []
    assert created == []


@pytest.mark.parametrize(
    ("token_url", "extra_hosts"),
    [
        (f"{BASE_URL}/oauth/token", ()),
        ("https://login.microsoftonline.com/tenant/oauth2/v2.0/token", ()),
        ("https://oauth2.googleapis.com/token", ()),
        ("https://accounts.google.com/o/oauth2/token", ()),
        ("https://auth.example.com/token", ("auth.example.com",)),
    ],
    ids=[
        "same-host-as-base",
        "microsoft",
        "google-oauth2",
        "google-accounts",
        "extra-allowlist",
    ],
)
def test_model__oauth2_token_url_same_host_or_allowlisted_is_accepted(
    monkeypatch: pytest.MonkeyPatch, token_url: str, extra_hosts: tuple[str, ...]
) -> None:
    created = _recording_litellm(monkeypatch)
    reader = FakeSecretReader({SECRET_ARN: _oauth_secret(token_url=token_url)})
    transport = FakeTokenTransport()

    model_module.build_model(
        _oauth_profile(),
        secrets_reader=reader,
        resolver=FakeResolver(),
        token_transport=transport,
        clock=FakeClock(),
        extra_allowed_auth_hosts=extra_hosts,
    )

    assert len(transport.requests) == 1
    assert transport.requests[0]["url"] == token_url
    assert created[0]["kwargs"]["api_key"] == ACCESS_TOKEN


@pytest.mark.parametrize(
    ("status", "payload", "raises", "body"),
    [
        (200, {"expires_in": 3600}, None, None),
        (200, {"access_token": "", "expires_in": 3600}, None, None),
        (200, {"access_token": ACCESS_TOKEN, "expires_in": "3600"}, None, None),
        (200, {"access_token": ACCESS_TOKEN, "expires_in": True}, None, None),
        (200, {"access_token": ACCESS_TOKEN}, None, None),
        (401, {"error": f"invalid_client {CLIENT_SECRET}"}, None, None),
        (400, {"error": f"invalid_grant {CLIENT_SECRET}"}, None, None),
        (500, {"error": f"server error {ACCESS_TOKEN}"}, None, None),
        (200, None, None, json.dumps(["not", "an", "object"])),
        (200, None, None, f"not-json-{CLIENT_SECRET}"),
        (200, {}, TimeoutError(f"timed out {CLIENT_SECRET}"), None),
        (200, {}, OSError(f"connection refused {CLIENT_SECRET}"), None),
    ],
    ids=[
        "no-access-token",
        "empty-access-token",
        "expires-in-string",
        "expires-in-bool",
        "no-expires-in",
        "status-401",
        "status-400",
        "status-500",
        "json-array",
        "non-json-body",
        "transport-timeout",
        "transport-connection",
    ],
)
def test_model__oauth2_exchange_failure_is_a_configuration_error_with_zero_model_calls(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    payload: Mapping[str, Any] | None,
    raises: Exception | None,
    body: str | None,
) -> None:
    created = _recording_litellm(monkeypatch)
    reader = FakeSecretReader({SECRET_ARN: _oauth_secret()})
    transport = FakeTokenTransport(payload, status=status, raises=raises, body=body)

    with pytest.raises(profile.ConfigurationError) as exc_info:
        model_module.build_model(
            _oauth_profile(),
            secrets_reader=reader,
            resolver=FakeResolver(),
            token_transport=transport,
            clock=FakeClock(),
        )

    message = str(exc_info.value)
    assert exc_info.value.code == "ModelProviderConfigError"
    assert "fast" in message
    assert CLIENT_SECRET not in message
    assert ACCESS_TOKEN not in message
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert created == []


@pytest.mark.parametrize(
    ("secret", "detail_hint"),
    [
        (SECRET, "not a JSON object"),
        (
            json.dumps({"clientId": "c", "tokenUrl": f"{BASE_URL}/token"}),
            "clientSecret",
        ),
        (
            json.dumps(
                {"clientSecret": CLIENT_SECRET, "tokenUrl": f"{BASE_URL}/token"}
            ),
            "clientId",
        ),
        (json.dumps({"clientId": "c", "clientSecret": CLIENT_SECRET}), "tokenUrl"),
        (
            json.dumps(
                {"clientId": "c", "clientSecret": "", "tokenUrl": f"{BASE_URL}/t"}
            ),
            "clientSecret",
        ),
        (
            json.dumps(
                {"clientId": "c", "clientSecret": CLIENT_SECRET, "tokenUrl": 42}
            ),
            "tokenUrl",
        ),
        (
            json.dumps(
                {
                    "clientId": "c",
                    "clientSecret": CLIENT_SECRET,
                    "tokenUrl": f"{BASE_URL}/t",
                    "scope": 7,
                }
            ),
            "scope",
        ),
    ],
    ids=[
        "raw-string",
        "missing-client-secret",
        "missing-client-id",
        "missing-token-url",
        "empty-client-secret",
        "non-string-token-url",
        "non-string-scope",
    ],
)
def test_model__malformed_oauth_secret_is_a_configuration_error_with_zero_calls(
    monkeypatch: pytest.MonkeyPatch, secret: str, detail_hint: str
) -> None:
    created = _recording_litellm(monkeypatch)
    reader = FakeSecretReader({SECRET_ARN: secret})
    transport = FakeTokenTransport()

    with pytest.raises(profile.ConfigurationError) as exc_info:
        model_module.build_model(
            _oauth_profile(),
            secrets_reader=reader,
            resolver=FakeResolver(),
            token_transport=transport,
            clock=FakeClock(),
        )

    message = str(exc_info.value)
    assert exc_info.value.code == "ModelProviderConfigError"
    assert "fast" in message
    assert detail_hint in message
    assert CLIENT_SECRET not in message
    assert transport.requests == []
    assert created == []


# ---------------------------------------------------------------------------
# Fallback loop: classification, one-hop retry, observability (design ›
# Profile resolution to LiteLLM › Fallback loop)
# ---------------------------------------------------------------------------

FALLBACK_SECRET_ARN = (
    "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-reasoning-a1b2c3"
)
FALLBACK_SECRET = "test-fallback-secret-value"


def _http_request() -> Any:
    return httpx.Request("POST", "https://provider.example/v1/chat/completions")


def _http_response(status: int) -> httpx.Response:
    return httpx.Response(status, request=_http_request())


def _exception_catalogue() -> list[tuple[Exception, str | None, str]]:
    return [
        (TimeoutError("timed out"), "timeout", "builtin-timeout"),
        (
            Timeout(message="timed out", model="m", llm_provider="p"),
            "timeout",
            "litellm-timeout",
        ),
        (openai.APITimeoutError(request=_http_request()), "timeout", "openai-timeout"),
        (
            APIConnectionError(
                message="connection failed", model="m", llm_provider="p"
            ),
            "connection",
            "litellm-connection",
        ),
        (
            RateLimitError(message="too many requests", model="m", llm_provider="p"),
            "rate_limited",
            "rate-limit-error",
        ),
        (
            APIError(status_code=429, message="slow down", model="m", llm_provider="p"),
            "rate_limited",
            "api-error-429",
        ),
        (
            InternalServerError(message="server error", model="m", llm_provider="p"),
            "provider_error",
            "internal-server-error",
        ),
        (
            ServiceUnavailableError(message="unavailable", model="m", llm_provider="p"),
            "provider_error",
            "service-unavailable",
        ),
        (
            BadGatewayError(message="bad gateway", model="m", llm_provider="p"),
            "provider_error",
            "bad-gateway",
        ),
        (
            APIError(
                status_code=503, message="unavailable", model="m", llm_provider="p"
            ),
            "provider_error",
            "api-error-503",
        ),
        (
            AuthenticationError(message="bad key", model="m", llm_provider="p"),
            None,
            "authentication-error",
        ),
        (
            PermissionDeniedError(
                message="forbidden",
                llm_provider="p",
                model="m",
                response=_http_response(403),
            ),
            None,
            "permission-denied",
        ),
        (
            BadRequestError(message="bad request", model="m", llm_provider="p"),
            None,
            "bad-request",
        ),
        (
            NotFoundError(message="missing", model="m", llm_provider="p"),
            None,
            "not-found",
        ),
        (
            ContextWindowExceededError(message="too long", model="m", llm_provider="p"),
            None,
            "context-window-exceeded",
        ),
        (
            APIError(
                status_code=401, message="unauthorized", model="m", llm_provider="p"
            ),
            None,
            "api-error-401",
        ),
        (
            APIError(status_code=400, message="invalid", model="m", llm_provider="p"),
            None,
            "api-error-400",
        ),
        (ValueError("unexpected"), None, "unknown-exception"),
    ]


@pytest.mark.parametrize(
    ("exc", "expected", "label"),
    _exception_catalogue(),
    ids=[label for _exc, _expected, label in _exception_catalogue()],
)
def test_model__provider_failure_classification_table(
    exc: Exception, expected: str | None, label: str
) -> None:
    assert model_module.classify_provider_failure(exc) == expected


class ScriptedInvoke:
    """``invoke(model)`` double: raises the scripted failures, then returns the answer."""

    def __init__(
        self,
        failures: list[Exception],
        *,
        answer: str = "fallback answer",
    ) -> None:
        self.failures = list(failures)
        self.answer = answer
        self.calls = 0
        self.models: list[Any] = []

    def __call__(self, model: Any) -> str:
        self.calls += 1
        self.models.append(model)
        if self.failures:
            raise self.failures.pop(0)
        return self.answer


class ScriptedResolveFallback:
    """``resolve_fallback(name)`` double recording calls."""

    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome
        self.calls: list[str] = []

    def __call__(self, profile_name: str) -> profile.ResolvedProfile:
        self.calls.append(profile_name)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome  # type: ignore[no-any-return]


def _reasoning_profile(**overrides: Any) -> profile.ResolvedProfile:
    values: dict[str, Any] = {
        "profileName": "reasoning",
        "provider": "openai",
        "modelId": "gpt-4o",
        "baseUrl": "https://api.openai.com/v1",
        "secretReference": FALLBACK_SECRET_ARN,
        "fallbackProfileName": "fast",
        "timeoutSeconds": 45,
        "maxTokens": 4096,
    }
    values.update(overrides)
    return _resolved(**values)


def _fallback_profile(**overrides: Any) -> profile.ResolvedProfile:
    values: dict[str, Any] = {"profileName": "fast", "fallbackProfileName": None}
    values.update(overrides)
    return _resolved(**values)


def _run(
    *,
    resolved: profile.ResolvedProfile,
    invoke: Any,
    resolve_fallback: Any,
    reader: Any = None,
    resolver: Any = None,
    correlation_id: str = CORRELATION,
) -> Any:
    default_reader = FakeSecretReader(
        {FALLBACK_SECRET_ARN: SECRET, SECRET_ARN: FALLBACK_SECRET}
    )
    return model_module.run_with_fallback(
        profile=resolved,
        invoke=invoke,
        agent=AGENT,
        correlation_id=correlation_id,
        resolve_fallback=resolve_fallback,
        secrets_reader=reader if reader is not None else default_reader,
        resolver=resolver if resolver is not None else FakeResolver(),
        token_transport=FakeTokenTransport(),
        clock=FakeClock(),
    )


def _fallback_log_records(capture: _LogCapture) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for record in capture.records:
        if getattr(record, "event", None) == "model_fallback_used":
            records.append(
                {
                    "event": getattr(record, "event", None),
                    "agent": getattr(record, "agent", None),
                    "correlation_id": getattr(record, "correlation_id", None),
                    "primary_profile": getattr(record, "primary_profile", None),
                    "fallback_profile": getattr(record, "fallback_profile", None),
                    "primary_error_category": getattr(
                        record, "primary_error_category", None
                    ),
                    "result": getattr(record, "result", None),
                    "message": record.getMessage(),
                }
            )
    return records


def test_model__run_with_fallback_returns_the_primary_result_without_fallback(
    monkeypatch: pytest.MonkeyPatch, metrics: RecordingMetrics, log_capture: _LogCapture
) -> None:
    created = _recording_litellm(monkeypatch)
    invoke = ScriptedInvoke([], answer="primary answer")
    resolve_fallback = ScriptedResolveFallback(_fallback_profile())

    outcome = _run(
        resolved=_reasoning_profile(fallbackProfileName=None),
        invoke=invoke,
        resolve_fallback=resolve_fallback,
    )

    assert outcome.result == "primary answer"
    assert outcome.profile_name == "reasoning"
    assert outcome.fallback_used is False
    assert invoke.calls == 1
    assert len(created) == 1
    assert created[0]["model"] == "openai/gpt-4o"
    assert resolve_fallback.calls == []
    assert metrics.calls == []
    assert _fallback_log_records(log_capture) == []


@pytest.mark.parametrize(
    ("primary_error", "expected_category", "label"),
    [
        (TimeoutError("timed out"), "timeout", "timeout"),
        (
            Timeout(message="timed out", model="m", llm_provider="p"),
            "timeout",
            "litellm-timeout",
        ),
        (
            APIConnectionError(message="reset", model="m", llm_provider="p"),
            "connection",
            "connection",
        ),
        (
            RateLimitError(message="429", model="m", llm_provider="p"),
            "rate_limited",
            "rate-limited",
        ),
        (
            InternalServerError(message="500", model="m", llm_provider="p"),
            "provider_error",
            "internal-server-error",
        ),
        (
            ServiceUnavailableError(message="503", model="m", llm_provider="p"),
            "provider_error",
            "service-unavailable",
        ),
        (
            BadGatewayError(message="502", model="m", llm_provider="p"),
            "provider_error",
            "bad-gateway",
        ),
        (
            APIError(status_code=500, message="500", model="m", llm_provider="p"),
            "provider_error",
            "api-error-500",
        ),
    ],
    ids=[
        "timeout",
        "litellm-timeout",
        "connection",
        "rate-limited",
        "internal-500",
        "service-503",
        "gateway-502",
        "api-500",
    ],
)
def test_model__one_hop_fallback_on_provider_side_failure(
    monkeypatch: pytest.MonkeyPatch,
    metrics: RecordingMetrics,
    log_capture: _LogCapture,
    primary_error: Exception,
    expected_category: str,
    label: str,
) -> None:
    created = _recording_litellm(monkeypatch)
    reader = FakeSecretReader(
        {FALLBACK_SECRET_ARN: SECRET, SECRET_ARN: FALLBACK_SECRET}
    )
    invoke = ScriptedInvoke([primary_error], answer="fallback answer")
    resolve_fallback = ScriptedResolveFallback(_fallback_profile())

    outcome = _run(
        resolved=_reasoning_profile(),
        invoke=invoke,
        resolve_fallback=resolve_fallback,
        reader=reader,
    )

    assert outcome.result == "fallback answer"
    assert outcome.profile_name == "fast"
    assert outcome.fallback_used is True
    assert invoke.calls == 2
    assert len(created) == 2
    assert created[0]["model"] == "openai/gpt-4o"
    assert created[1]["model"] == "anthropic/claude-3-5-haiku-20241022"
    assert created[1]["kwargs"]["api_base"] == BASE_URL
    assert created[1]["kwargs"]["timeout"] == 30
    assert created[1]["kwargs"]["max_tokens"] == 2048
    assert resolve_fallback.calls == ["fast"]

    used = metrics.by_name("ModelFallbackUsed")
    assert len(used) == 1
    assert used[0] == {
        "unit": "Count",
        "value": 1,
        "dimensions": {
            "Agent": AGENT,
            "PrimaryProfile": "reasoning",
            "FallbackProfile": "fast",
        },
    }
    assert metrics.by_name("ModelFallbackFailed") == []

    records = _fallback_log_records(log_capture)
    assert len(records) == 1
    assert records[0]["agent"] == AGENT
    assert records[0]["correlation_id"] == CORRELATION
    assert records[0]["primary_profile"] == "reasoning"
    assert records[0]["fallback_profile"] == "fast"
    assert records[0]["primary_error_category"] == expected_category
    assert records[0]["result"] == "ok"
    assert SECRET not in str(records[0])
    assert FALLBACK_SECRET not in str(records[0])


@pytest.mark.parametrize(
    ("exc", "label"),
    [
        (
            AuthenticationError(
                message=f"bad key {SECRET}", model="m", llm_provider="p"
            ),
            "authentication-error-401",
        ),
        (
            PermissionDeniedError(
                message=f"forbidden {SECRET}",
                llm_provider="p",
                model="m",
                response=_http_response(403),
            ),
            "permission-denied-403",
        ),
        (
            BadRequestError(
                message=f"bad request {SECRET}", model="m", llm_provider="p"
            ),
            "bad-request-400",
        ),
        (
            NotFoundError(message=f"missing {SECRET}", model="m", llm_provider="p"),
            "not-found-404",
        ),
        (
            ContextWindowExceededError(
                message=f"too long {SECRET}", model="m", llm_provider="p"
            ),
            "context-window-exceeded",
        ),
        (
            APIError(
                status_code=401,
                message=f"unauthorized {SECRET}",
                model="m",
                llm_provider="p",
            ),
            "api-error-401",
        ),
        (
            APIError(
                status_code=400,
                message=f"invalid {SECRET}",
                model="m",
                llm_provider="p",
            ),
            "api-error-400",
        ),
    ],
    ids=[
        "authentication-401",
        "permission-denied-403",
        "bad-request-400",
        "not-found-404",
        "context-window-exceeded",
        "api-401",
        "api-400",
    ],
)
def test_model__no_fallback_on_rejected_requests(
    monkeypatch: pytest.MonkeyPatch,
    metrics: RecordingMetrics,
    log_capture: _LogCapture,
    exc: Exception,
    label: str,
) -> None:
    created = _recording_litellm(monkeypatch)
    invoke = ScriptedInvoke([exc])
    resolve_fallback = ScriptedResolveFallback(_fallback_profile())

    with pytest.raises(profile.ConfigurationError) as exc_info:
        _run(
            resolved=_reasoning_profile(),
            invoke=invoke,
            resolve_fallback=resolve_fallback,
        )

    assert exc_info.value.code == "ModelProviderConfigError"
    assert "reasoning" in str(exc_info.value)
    assert SECRET not in str(exc_info.value)
    assert SECRET not in repr(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert invoke.calls == 1
    assert len(created) == 1
    assert resolve_fallback.calls == []
    assert metrics.calls == []
    assert _fallback_log_records(log_capture) == []


def test_model__provider_failure_without_a_declared_fallback_fails_with_the_primary_reason(
    monkeypatch: pytest.MonkeyPatch, metrics: RecordingMetrics, log_capture: _LogCapture
) -> None:
    created = _recording_litellm(monkeypatch)
    invoke = ScriptedInvoke([TimeoutError("timed out")])
    resolve_fallback = ScriptedResolveFallback(_fallback_profile())

    with pytest.raises(profile.ConfigurationError) as exc_info:
        _run(
            resolved=_reasoning_profile(fallbackProfileName=None),
            invoke=invoke,
            resolve_fallback=resolve_fallback,
        )

    assert exc_info.value.code == "ModelProviderUnavailable"
    assert "reasoning" in str(exc_info.value)
    assert "timeout" in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert invoke.calls == 1
    assert len(created) == 1
    assert resolve_fallback.calls == []
    assert metrics.calls == []
    assert _fallback_log_records(log_capture) == []


@pytest.mark.parametrize(
    ("fallback_outcome", "reason_hint"),
    [
        (
            profile.ConfigurationError(
                "ProfileNotFound", "model profile 'fast' was not found"
            ),
            "not found",
        ),
        (
            profile.ConfigurationError(
                "ProfileDeactivated", "model profile 'fast' is deactivated"
            ),
            "deactivated",
        ),
        (
            profile.ConfigurationError(
                "SecretReferenceMissing",
                "model profile 'fast' references a missing secret reference",
            ),
            "missing secret reference",
        ),
        (
            profile.ConfigurationError(
                "RegistryUnavailable",
                "model registry unavailable while resolving profile 'fast'",
            ),
            "unavailable",
        ),
        (
            RuntimeError(f"unexpected resolution failure carrying {FALLBACK_SECRET}"),
            "unavailable",
        ),
    ],
    ids=["not-found", "deactivated", "dangling", "registry-unavailable", "unexpected"],
)
def test_model__unresolvable_fallback_reports_both_reasons_with_zero_fallback_calls(
    monkeypatch: pytest.MonkeyPatch,
    metrics: RecordingMetrics,
    log_capture: _LogCapture,
    fallback_outcome: Exception,
    reason_hint: str,
) -> None:
    created = _recording_litellm(monkeypatch)
    invoke = ScriptedInvoke([TimeoutError("timed out")])
    resolve_fallback = ScriptedResolveFallback(fallback_outcome)

    with pytest.raises(profile.ConfigurationError) as exc_info:
        _run(
            resolved=_reasoning_profile(),
            invoke=invoke,
            resolve_fallback=resolve_fallback,
        )

    message = str(exc_info.value)
    assert exc_info.value.code == "FallbackProfileUnresolvable"
    assert "reasoning" in message
    assert "fast" in message
    assert "timeout" in message
    assert reason_hint in message
    assert SECRET not in message
    assert FALLBACK_SECRET not in message
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    # Only the primary model was built and called: zero fallback calls.
    assert invoke.calls == 1
    assert len(created) == 1
    assert resolve_fallback.calls == ["fast"]

    used = metrics.by_name("ModelFallbackUsed")
    assert len(used) == 1
    assert used[0]["value"] == 1
    assert metrics.count("ModelFallbackFailed") == 1
    failed = metrics.by_name("ModelFallbackFailed")[0]
    assert failed["dimensions"] == {
        "Agent": AGENT,
        "PrimaryProfile": "reasoning",
        "FallbackProfile": "fast",
    }

    records = _fallback_log_records(log_capture)
    assert len(records) == 1
    assert records[0]["result"] == "failed"
    assert records[0]["primary_error_category"] == "timeout"
    assert SECRET not in str(records)
    assert FALLBACK_SECRET not in str(records)


def test_model__fallback_build_failure_is_reported_with_both_reasons(
    monkeypatch: pytest.MonkeyPatch, metrics: RecordingMetrics, log_capture: _LogCapture
) -> None:
    created = _recording_litellm(monkeypatch)

    class FlakyReader:
        def __call__(self, reference: str) -> str:
            if reference == FALLBACK_SECRET_ARN:
                return SECRET
            raise secrets_cache.SecretFetchError("SecretStoreUnavailable", reference)

    invoke = ScriptedInvoke([TimeoutError("timed out")])
    resolve_fallback = ScriptedResolveFallback(_fallback_profile())

    with pytest.raises(profile.ConfigurationError) as exc_info:
        _run(
            resolved=_reasoning_profile(),
            invoke=invoke,
            resolve_fallback=resolve_fallback,
            reader=FlakyReader(),
        )

    message = str(exc_info.value)
    assert exc_info.value.code == "FallbackProfileUnresolvable"
    assert "reasoning" in message
    assert "fast" in message
    assert "timeout" in message
    assert "could not be fetched" in message
    assert SECRET not in message
    assert FALLBACK_SECRET not in message
    assert invoke.calls == 1
    assert len(created) == 1
    assert metrics.count("ModelFallbackFailed") == 1
    assert _fallback_log_records(log_capture)[0]["result"] == "failed"


def test_model__invalid_fallback_base_url_reports_both_reasons(
    monkeypatch: pytest.MonkeyPatch, metrics: RecordingMetrics, log_capture: _LogCapture
) -> None:
    _recording_litellm(monkeypatch)
    invoke = ScriptedInvoke([TimeoutError("timed out")])
    resolve_fallback = ScriptedResolveFallback(
        _fallback_profile(baseUrl="https://127.0.0.1")
    )

    with pytest.raises(profile.ConfigurationError) as exc_info:
        _run(
            resolved=_reasoning_profile(),
            invoke=invoke,
            resolve_fallback=resolve_fallback,
        )

    message = str(exc_info.value)
    assert exc_info.value.code == "FallbackProfileUnresolvable"
    assert "reasoning" in message
    assert "fast" in message
    assert "timeout" in message
    assert "baseUrl" in message
    assert invoke.calls == 1
    assert metrics.count("ModelFallbackFailed") == 1


def test_model__fallback_call_failure_reports_both_attempts_and_stops_the_chain(
    monkeypatch: pytest.MonkeyPatch, metrics: RecordingMetrics, log_capture: _LogCapture
) -> None:
    created = _recording_litellm(monkeypatch)
    invoke = ScriptedInvoke(
        [
            TimeoutError("timed out"),
            RateLimitError(
                message=f"429 {FALLBACK_SECRET}", model="m", llm_provider="p"
            ),
        ]
    )
    # The fallback declares its own fallback; it must never be walked to.
    resolve_fallback = ScriptedResolveFallback(
        _fallback_profile(fallbackProfileName="third")
    )

    with pytest.raises(profile.ConfigurationError) as exc_info:
        _run(
            resolved=_reasoning_profile(),
            invoke=invoke,
            resolve_fallback=resolve_fallback,
        )

    message = str(exc_info.value)
    assert exc_info.value.code == "ModelProviderUnavailable"
    assert "reasoning" in message
    assert "fast" in message
    assert "timeout" in message
    assert "rate_limited" in message
    assert SECRET not in message
    assert FALLBACK_SECRET not in message
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert invoke.calls == 2
    assert len(created) == 2
    assert resolve_fallback.calls == ["fast"]

    assert metrics.count("ModelFallbackUsed") == 1
    assert metrics.count("ModelFallbackFailed") == 1
    records = _fallback_log_records(log_capture)
    assert len(records) == 1
    assert records[0]["result"] == "failed"
    assert records[0]["primary_error_category"] == "timeout"
    assert records[0]["fallback_profile"] == "fast"
    assert FALLBACK_SECRET not in str(records)


def test_model__fallback_call_rejected_from_the_fallback_provider_is_a_config_error(
    monkeypatch: pytest.MonkeyPatch, metrics: RecordingMetrics, log_capture: _LogCapture
) -> None:
    _recording_litellm(monkeypatch)
    invoke = ScriptedInvoke(
        [
            TimeoutError("timed out"),
            AuthenticationError(
                message=f"rejected {FALLBACK_SECRET}", model="m", llm_provider="p"
            ),
        ]
    )
    resolve_fallback = ScriptedResolveFallback(_fallback_profile())

    with pytest.raises(profile.ConfigurationError) as exc_info:
        _run(
            resolved=_reasoning_profile(),
            invoke=invoke,
            resolve_fallback=resolve_fallback,
        )

    message = str(exc_info.value)
    assert exc_info.value.code == "ModelProviderConfigError"
    assert "fast" in message
    assert FALLBACK_SECRET not in message
    assert invoke.calls == 2
    assert resolve_fallback.calls == ["fast"]
    assert metrics.count("ModelFallbackUsed") == 1
    assert metrics.count("ModelFallbackFailed") == 1
    assert _fallback_log_records(log_capture)[0]["result"] == "failed"


def test_model__default_fallback_resolution_uses_the_profile_resolution_operation(
    monkeypatch: pytest.MonkeyPatch, metrics: RecordingMetrics, log_capture: _LogCapture
) -> None:
    _recording_litellm(monkeypatch)
    captured: list[dict[str, Any]] = []

    def fake_resolve_profile(**kwargs: Any) -> profile.ResolvedProfile:
        captured.append(kwargs)
        return _fallback_profile()

    monkeypatch.setattr(profile, "resolve_profile", fake_resolve_profile)

    invoke = ScriptedInvoke([TimeoutError("timed out")], answer="fallback answer")
    outcome = model_module.run_with_fallback(
        profile=_reasoning_profile(),
        invoke=invoke,
        agent=AGENT,
        correlation_id=CORRELATION,
        secrets_reader=FakeSecretReader(
            {FALLBACK_SECRET_ARN: SECRET, SECRET_ARN: FALLBACK_SECRET}
        ),
        resolver=FakeResolver(),
        token_transport=FakeTokenTransport(),
        clock=FakeClock(),
    )

    assert outcome.result == "fallback answer"
    assert outcome.fallback_used is True
    assert outcome.profile_name == "fast"
    assert len(captured) == 1
    assert captured[0]["profile_name"] == "fast"
    assert captured[0]["correlation_id"] == CORRELATION


def test_model__primary_build_failure_is_a_configuration_error_with_zero_model_calls(
    monkeypatch: pytest.MonkeyPatch, metrics: RecordingMetrics, log_capture: _LogCapture
) -> None:
    created = _recording_litellm(monkeypatch)
    invoke = ScriptedInvoke([], answer="never")
    resolve_fallback = ScriptedResolveFallback(_fallback_profile())

    class MissingReader:
        def __call__(self, reference: str) -> str:
            raise secrets_cache.SecretFetchError("SecretReferenceMissing", reference)

    with pytest.raises(profile.ConfigurationError) as exc_info:
        _run(
            resolved=_reasoning_profile(),
            invoke=invoke,
            resolve_fallback=resolve_fallback,
            reader=MissingReader(),
        )

    assert exc_info.value.code == "SecretReferenceMissing"
    assert "reasoning" in str(exc_info.value)
    assert FALLBACK_SECRET_ARN in str(exc_info.value)
    assert SECRET not in str(exc_info.value)
    assert invoke.calls == 0
    assert created == []
    assert resolve_fallback.calls == []
    assert metrics.calls == []
    assert _fallback_log_records(log_capture) == []


# ---------------------------------------------------------------------------
# VI-3 pinning and configuration hygiene
# ---------------------------------------------------------------------------


def test_model__vi3_installed_adk_litellm_pins_the_constructor_kwargs_and_pass_through() -> (
    None
):
    import importlib.metadata
    import inspect

    from google.adk.models import lite_llm as adk_lite_llm

    signature = inspect.signature(adk_lite_llm.LiteLlm.__init__)
    parameter_names = list(signature.parameters)
    assert parameter_names[:2] == ["self", "model"]
    assert any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in signature.parameters.values()
    )

    built = model_module.build_model(
        _resolved(),
        secrets_reader=_readers(),
        resolver=FakeResolver(),
        clock=FakeClock(),
    )

    assert isinstance(built, adk_lite_llm.LiteLlm)
    assert built.model == "anthropic/claude-3-5-haiku-20241022"
    additional = built._additional_args
    assert additional["api_base"] == BASE_URL
    assert additional["api_key"] == SECRET
    assert additional["timeout"] == 30
    assert additional["max_tokens"] == 2048
    assert SECRET not in repr(built)
    assert SECRET not in str(built)
    assert importlib.metadata.version("google-adk")
    assert importlib.metadata.version("litellm")


def test_model__no_provider_base_url_or_model_id_literal_in_agent_configuration() -> (
    None
):
    from pathlib import Path

    source_root = Path(__file__).resolve().parents[1] / "src" / "galaxy_sample_agent"
    forbidden = (
        "api.anthropic.com",
        "api.openai.com",
        "generativelanguage.googleapis.com",
        "bedrock-runtime",
        "claude-3",
        "gpt-4",
        "gemini-1",
        "o1-mini",
    )
    offenders: list[str] = []
    for path in sorted(source_root.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for token in forbidden:
            if token in text:
                offenders.append(f"{path.relative_to(source_root)}: {token}")
    assert offenders == []


def test_model__runtime_modules_never_import_the_testing_package() -> None:
    from pathlib import Path

    runtime_root = (
        Path(__file__).resolve().parents[1] / "src" / "galaxy_sample_agent" / "runtime"
    )
    offenders: list[str] = []
    for path in sorted(runtime_root.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if (
            "galaxy_sample_agent.testing" in text
            or "from galaxy_sample_agent import testing" in text
        ):
            offenders.append(str(path.name))
    assert offenders == []


def _emf_documents(text: str) -> list[dict[str, Any]]:
    """Parse the EMF metric documents from captured stdout."""
    documents: list[dict[str, Any]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            payload = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(payload, dict) and "_aws" in payload:
            documents.append(payload)
    return documents


def test_model__fallback_metrics_are_emitted_as_emf_and_dimensions_do_not_leak(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    recwarn: pytest.WarningsRecorder,
) -> None:
    provider = Metrics(namespace="Galaxy", service="sample-agent")
    monkeypatch.setattr(model_module, "_metrics", provider)

    model_module._emit_fallback_observability(
        agent="sample-agent",
        correlation_id="corr-1",
        primary_profile="reasoning",
        fallback_profile="fast",
        primary_error_category="timeout",
        result="ok",
    )

    first_documents = _emf_documents(capsys.readouterr().out)
    assert len(first_documents) == 1
    first = first_documents[0]
    first_metrics = first["_aws"]["CloudWatchMetrics"][0]
    assert first_metrics["Namespace"] == "Galaxy"
    assert [metric["Name"] for metric in first_metrics["Metrics"]] == [
        "ModelFallbackUsed"
    ]
    assert first["Agent"] == "sample-agent"
    assert first["PrimaryProfile"] == "reasoning"
    assert first["FallbackProfile"] == "fast"
    assert first["ModelFallbackUsed"] == [1.0]
    assert "ModelFallbackFailed" not in first
    # The emitted metric set is flushed and cleared: no state survives.
    assert provider.provider.metric_set == {}
    assert provider.provider.dimension_set == {}
    assert provider.provider.dimension_sets == []

    model_module._emit_fallback_observability(
        agent="other-agent",
        correlation_id="corr-2",
        primary_profile="slow",
        fallback_profile="tiny",
        primary_error_category="provider_error",
        result="failed",
    )

    second_documents = _emf_documents(capsys.readouterr().out)
    assert len(second_documents) == 1
    second = second_documents[0]
    second_metrics = second["_aws"]["CloudWatchMetrics"][0]
    assert sorted(metric["Name"] for metric in second_metrics["Metrics"]) == [
        "ModelFallbackFailed",
        "ModelFallbackUsed",
    ]
    assert second["Agent"] == "other-agent"
    assert second["PrimaryProfile"] == "slow"
    assert second["FallbackProfile"] == "tiny"
    assert second["ModelFallbackUsed"] == [1.0]
    assert second["ModelFallbackFailed"] == [1.0]
    # No dimension from the previous emission leaks into the second metric set.
    assert second["Agent"] != "sample-agent"
    assert second["FallbackProfile"] != "fast"
    assert provider.provider.metric_set == {}
    assert provider.provider.dimension_set == {}
    assert provider.provider.dimension_sets == []
    assert not any(
        isinstance(warning.message, PowertoolsUserWarning) for warning in recwarn.list
    )


def test_model__fallback_metric_is_isolated_from_a_foreign_shared_metrics_buffer(
    capsys: pytest.CaptureFixture[str],
    recwarn: pytest.WarningsRecorder,
) -> None:
    """Review-code F12 regression: a foreign ``Metrics()`` in the process (for
    example ``galaxy_common``'s handler metrics adding ``HandlerInvocation``)
    shares the Powertools class-level metric/dimension buffers with any
    module-level ``Metrics`` instance. Flushing the fallback metric must emit
    only the fallback document and must neither merge that foreign metric into
    it nor wipe the foreign buffer."""
    foreign = Metrics(namespace="OtherNamespace", service="other-service")
    foreign.add_metric("HandlerInvocation", "Count", 1)
    try:
        model_module._emit_fallback_observability(
            agent="sample-agent",
            correlation_id="corr-isolated",
            primary_profile="reasoning",
            fallback_profile="fast",
            primary_error_category="timeout",
            result="ok",
        )

        documents = _emf_documents(capsys.readouterr().out)
        assert len(documents) == 1
        document = documents[0]
        definition = document["_aws"]["CloudWatchMetrics"][0]
        assert definition["Namespace"] == "Galaxy"
        assert [metric["Name"] for metric in definition["Metrics"]] == [
            "ModelFallbackUsed"
        ]
        assert "HandlerInvocation" not in json.dumps(document)
        # The foreign buffer is neither flushed into our document nor cleared.
        assert "HandlerInvocation" in foreign.provider.metric_set
        assert not any(
            isinstance(warning.message, PowertoolsUserWarning)
            for warning in recwarn.list
        )
    finally:
        foreign.clear_metrics()
