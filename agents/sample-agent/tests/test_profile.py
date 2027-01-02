"""Per-request model-registry binding lookup and profile resolution (task 2.2).

Covers design › Profile resolution to LiteLLM and the resolution error matrix
(threat-model T-10 / S-3 / I-3): the binding lookup and resolution run for
every request with the runtime M2M bearer and the request's correlation id,
nothing is cached between requests, and each registry failure maps to its
named configuration error with no model call, no response body echoed and no
credential value anywhere.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from typing import Any

import pytest

from galaxy_sample_agent.testing import seams

SECRET_ARN = (
    "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-anthropic-d4e5f6"
)
SECRET_VALUE = "test-secret-value"
M2M_TOKEN = "runtime-m2m-token-sentinel"
CORRELATION = "corr-123"
BASE_URL = "https://registry.example"
BASE_PATH = f"{BASE_URL}/tmf-api/modelRegistryManagement/v1"
BINDING_URL = f"{BASE_PATH}/agentModelBinding?agent=sample-agent&limit=1"
RESOLUTION_URL = f"{BASE_PATH}/modelProfileResolution/fast"


def _profile() -> Any:
    from galaxy_sample_agent.runtime import profile

    return profile


class CountingTokenProvider:
    def __init__(self, token: str = M2M_TOKEN) -> None:
        self.token = token
        self.calls = 0

    def __call__(self) -> str:
        self.calls += 1
        return self.token


class RaisingTokenProvider:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc
        self.calls = 0

    def __call__(self) -> str:
        self.calls += 1
        raise self.exc


def _binding_rows(
    agent: str = "sample-agent", profile_name: str = "fast"
) -> list[dict[str, Any]]:
    return [
        {
            "id": "4d8e2b1a-0000-4000-8000-000000000001",
            "href": f"{BASE_PATH}/agentModelBinding/4d8e2b1a-0000-4000-8000-000000000001",
            "@type": "AgentModelBinding",
            "agent": agent,
            "profileName": profile_name,
            "createdAt": "2027-01-01T09:00:00Z",
            "updatedAt": "2027-01-01T09:00:00Z",
        }
    ]


def _resolution_payload(profile_name: str = "fast", **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "profileName": profile_name,
        "provider": "anthropic",
        "baseUrl": "https://api.anthropic.com",
        "modelId": "claude-3-5-haiku-20241022",
        "authType": "apiKey",
        "secretReference": SECRET_ARN,
        "timeoutSeconds": 30,
        "maxTokens": 2048,
        "fallbackProfileName": None,
        "resolvedAt": "2027-01-01T10:00:00Z",
    }
    payload.update(overrides)
    return payload


class FakeRegistry:
    """Model-registry HTTP double (the shape of ``HttpTransport``)."""

    def __init__(
        self,
        module: Any,
        *,
        binding: Any = None,
        resolution: Any = None,
        binding_raises: Exception | None = None,
        resolution_raises: Exception | None = None,
    ) -> None:
        self._module = module
        self.binding = binding
        self.resolution = resolution
        self.binding_raises = binding_raises
        self.resolution_raises = resolution_raises
        self.requests: list[dict[str, Any]] = []

    def __call__(
        self,
        method: str,
        url: str,
        headers: Any,
        timeout_s: float,
    ) -> Any:
        self.requests.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "timeout_s": timeout_s,
            }
        )
        binding = "/agentModelBinding?" in url
        if binding and self.binding_raises is not None:
            raise self.binding_raises
        if not binding and self.resolution_raises is not None:
            raise self.resolution_raises
        payload = self.binding if binding else self.resolution
        if isinstance(payload, tuple):
            status, body = payload
            return self._module.RegistryResponse(status=status, body=body)
        return self._module.RegistryResponse(status=200, body=json.dumps(payload))


def _registry(
    module: Any,
    *,
    binding: Any = None,
    resolution: Any = None,
) -> FakeRegistry:
    binding = binding if binding is not None else _binding_rows()
    resolution = resolution if resolution is not None else _resolution_payload("fast")
    return FakeRegistry(module, binding=binding, resolution=resolution)


def _resolve(
    module: Any,
    *,
    agent: str = "sample-agent",
    correlation_id: str = CORRELATION,
    token_provider: Any = None,
    http: Any = None,
    base_url: str | None = BASE_URL,
) -> Any:
    return module.resolve_agent_profile(
        agent=agent,
        correlation_id=correlation_id,
        token_provider=token_provider,
        http=http,
        base_url=base_url,
    )


@pytest.fixture(autouse=True)
def _reset_seams() -> Iterator[None]:
    seams.reset_seams()
    yield
    seams.reset_seams()


def test_profile__binding_lookup_and_resolution_carry_the_m2m_bearer_and_correlation_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GALAXY_MODEL_REGISTRY_API_URL", f"{BASE_URL}/")
    profile = _profile()
    registry = _registry(profile)
    token_provider = CountingTokenProvider()
    seams.set_http(registry)
    seams.set_token_provider(token_provider)

    resolved = _resolve(
        profile,
        token_provider=seams.get_token_provider(),
        http=seams.get_http(),
        base_url=None,
    )

    assert resolved.profileName == "fast"
    assert resolved.provider == "anthropic"
    assert resolved.baseUrl == "https://api.anthropic.com"
    assert resolved.modelId == "claude-3-5-haiku-20241022"
    assert resolved.authType == "apiKey"
    assert resolved.secretReference == SECRET_ARN
    assert resolved.timeoutSeconds == 30
    assert resolved.maxTokens == 2048
    assert resolved.fallbackProfileName is None

    assert token_provider.calls == 1
    assert profile.REGISTRY_TIMEOUT_SECONDS == 5.0
    assert len(registry.requests) == 2
    first, second = registry.requests
    assert first["method"] == second["method"] == "GET"
    assert first["url"] == BINDING_URL
    assert second["url"] == RESOLUTION_URL
    for request in registry.requests:
        assert request["timeout_s"] == profile.REGISTRY_TIMEOUT_SECONDS
        assert request["headers"]["Authorization"] == f"Bearer {M2M_TOKEN}"
        assert request["headers"]["X-Correlation-Id"] == CORRELATION
        assert request["headers"]["Accept"] == "application/json"

    assert SECRET_VALUE not in resolved.model_dump_json()
    assert SECRET_ARN in resolved.model_dump_json()


def test_profile__resolved_configuration_carries_every_profile_field() -> None:
    profile = _profile()
    resolution = _resolution_payload(
        "reasoning",
        provider="openai",
        baseUrl="https://api.openai.com/v1",
        modelId="gpt-4o",
        authType="oauth2ClientCredentials",
        fallbackProfileName="fast",
        contractAddedField="ignored",
    )
    registry = _registry(
        profile,
        binding=_binding_rows(profile_name="reasoning"),
        resolution=resolution,
    )
    token_provider = CountingTokenProvider()

    resolved = _resolve(
        profile,
        token_provider=token_provider,
        http=registry,
    )

    assert resolved.model_dump() == {
        "profileName": "reasoning",
        "provider": "openai",
        "baseUrl": "https://api.openai.com/v1",
        "modelId": "gpt-4o",
        "authType": "oauth2ClientCredentials",
        "secretReference": SECRET_ARN,
        "timeoutSeconds": 30,
        "maxTokens": 2048,
        "fallbackProfileName": "fast",
        "resolvedAt": "2027-01-01T10:00:00Z",
    }
    assert (
        registry.requests[1]["url"] == f"{BASE_PATH}/modelProfileResolution/reasoning"
    )


def test_profile__binding_and_resolution_are_fetched_for_every_request_without_a_cache() -> (
    None
):
    profile = _profile()
    registry = _registry(profile)
    token_provider = CountingTokenProvider()

    first = _resolve(profile, token_provider=token_provider, http=registry)
    second = _resolve(profile, token_provider=token_provider, http=registry)

    assert first.profileName == second.profileName == "fast"
    assert token_provider.calls == 2
    assert len(registry.requests) == 4
    assert [request["url"] for request in registry.requests] == [
        BINDING_URL,
        RESOLUTION_URL,
        BINDING_URL,
        RESOLUTION_URL,
    ]


def test_profile__rebinding_through_the_http_seam_applies_on_the_next_request() -> None:
    profile = _profile()
    token_provider = CountingTokenProvider()

    reasoning_registry = _registry(
        profile,
        binding=_binding_rows(profile_name="reasoning"),
        resolution=_resolution_payload("reasoning"),
    )
    seams.set_http(reasoning_registry)
    first = _resolve(
        profile,
        token_provider=token_provider,
        http=seams.get_http(),
    )
    assert first.profileName == "reasoning"
    assert len(reasoning_registry.requests) == 2

    fast_registry = _registry(
        profile,
        binding=_binding_rows(profile_name="fast"),
        resolution=_resolution_payload("fast"),
    )
    seams.set_http(fast_registry)
    second = _resolve(
        profile,
        token_provider=token_provider,
        http=seams.get_http(),
    )

    assert second.profileName == "fast"
    assert len(fast_registry.requests) == 2
    assert len(reasoning_registry.requests) == 2
    assert fast_registry.requests[1]["url"] == RESOLUTION_URL


def test_profile__zero_binding_rows_is_agent_not_bound() -> None:
    profile = _profile()
    registry = _registry(profile, binding=[])
    token_provider = CountingTokenProvider()

    with pytest.raises(profile.ConfigurationError) as exc_info:
        _resolve(profile, token_provider=token_provider, http=registry)

    assert exc_info.value.code == "AgentNotBound"
    assert "sample-agent" in str(exc_info.value)
    assert SECRET_VALUE not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    # The resolution call is never made: no profile is resolved.
    assert len(registry.requests) == 1
    assert registry.requests[0]["url"] == BINDING_URL


@pytest.mark.parametrize(
    ("code", "response"),
    [
        (
            "ProfileNotFound",
            (
                404,
                json.dumps(
                    {
                        "code": "404",
                        "reason": "ProfileNotFound",
                        "message": f"Model profile 'fast' not found {SECRET_VALUE}",
                        "status": "404",
                    }
                ),
            ),
        ),
        (
            "ProfileDeactivated",
            (
                409,
                json.dumps(
                    {
                        "code": "409",
                        "reason": "ProfileDeactivated",
                        "message": f"Model profile 'fast' is deactivated {SECRET_VALUE}",
                        "status": "409",
                    }
                ),
            ),
        ),
        (
            "SecretReferenceMissing",
            (
                409,
                json.dumps(
                    {
                        "code": "409",
                        "reason": "SecretReferenceMissing",
                        "message": (
                            f"Model profile 'fast' references missing secret "
                            f"'{SECRET_ARN}' {SECRET_VALUE}"
                        ),
                        "status": "409",
                    }
                ),
            ),
        ),
    ],
    ids=["not-found", "deactivated", "dangling"],
)
def test_profile__resolution_failure_matrix_maps_to_the_named_configuration_error(
    code: str, response: tuple[int, str]
) -> None:
    profile = _profile()
    registry = _registry(profile, resolution=response)
    token_provider = CountingTokenProvider()

    with pytest.raises(profile.ConfigurationError) as exc_info:
        _resolve(profile, token_provider=token_provider, http=registry)

    assert exc_info.value.code == code
    assert "fast" in str(exc_info.value)
    assert SECRET_VALUE not in str(exc_info.value)
    assert SECRET_VALUE not in repr(exc_info.value)
    assert SECRET_VALUE not in str(exc_info.value.args)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    # Only the binding lookup and the resolution call happened: no model call.
    assert len(registry.requests) == 2


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (409, json.dumps({"reason": "Conflict", "message": SECRET_VALUE})),
        (500, json.dumps({"reason": "InternalServerError", "message": SECRET_VALUE})),
        (502, json.dumps({"message": SECRET_VALUE})),
        (
            503,
            json.dumps({"reason": "SecretStoreUnavailable", "message": SECRET_VALUE}),
        ),
        (504, SECRET_VALUE),
        (200, "not-json"),
        (200, json.dumps({"profileName": "fast"})),
    ],
    ids=["409-conflict", "500", "502", "503", "504", "not-json", "incomplete"],
)
def test_profile__unexpected_resolution_response_is_registry_unavailable(
    status: int, body: str
) -> None:
    profile = _profile()
    registry = _registry(profile, resolution=(status, body))
    token_provider = CountingTokenProvider()

    with pytest.raises(profile.ConfigurationError) as exc_info:
        _resolve(profile, token_provider=token_provider, http=registry)

    assert exc_info.value.code == "RegistryUnavailable"
    assert "fast" in str(exc_info.value) or "sample-agent" in str(exc_info.value)
    assert SECRET_VALUE not in str(exc_info.value)
    assert SECRET_VALUE not in repr(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert len(registry.requests) == 2


@pytest.mark.parametrize(
    ("status", "body", "expected_code"),
    [
        (401, json.dumps({"message": SECRET_VALUE}), "RegistryUnauthorized"),
        (403, json.dumps({"message": SECRET_VALUE}), "RegistryUnauthorized"),
        (500, json.dumps({"message": SECRET_VALUE}), "RegistryUnavailable"),
        (503, json.dumps({"message": SECRET_VALUE}), "RegistryUnavailable"),
        (200, "not-json", "RegistryUnavailable"),
        (200, json.dumps({"rows": []}), "RegistryUnavailable"),
        (200, json.dumps([{"agent": "sample-agent"}]), "RegistryUnavailable"),
    ],
    ids=[
        "401",
        "403",
        "500",
        "503",
        "not-json",
        "not-a-list",
        "missing-profile-name",
    ],
)
def test_profile__binding_lookup_failures_map_to_the_named_configuration_error(
    status: int, body: str, expected_code: str
) -> None:
    profile = _profile()
    registry = _registry(profile, binding=(status, body))
    token_provider = CountingTokenProvider()

    with pytest.raises(profile.ConfigurationError) as exc_info:
        _resolve(profile, token_provider=token_provider, http=registry)

    assert exc_info.value.code == expected_code
    assert "sample-agent" in str(exc_info.value)
    assert SECRET_VALUE not in str(exc_info.value)
    assert SECRET_VALUE not in repr(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert len(registry.requests) == 1


@pytest.mark.parametrize("status", [401, 403])
def test_profile__resolution_unauthorized_is_registry_unauthorized(status: int) -> None:
    profile = _profile()
    registry = _registry(
        profile, resolution=(status, json.dumps({"message": SECRET_VALUE}))
    )
    token_provider = CountingTokenProvider()

    with pytest.raises(profile.ConfigurationError) as exc_info:
        _resolve(profile, token_provider=token_provider, http=registry)

    assert exc_info.value.code == "RegistryUnauthorized"
    assert "sample-agent" in str(exc_info.value)
    assert "fast" in str(exc_info.value)
    assert SECRET_VALUE not in str(exc_info.value)
    assert len(registry.requests) == 2


@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError(f"timed out {SECRET_VALUE}"),
        OSError(f"connection refused {SECRET_VALUE}"),
        RuntimeError(f"boom {SECRET_VALUE}"),
    ],
    ids=["timeout", "connection", "unexpected"],
)
def test_profile__binding_transport_failure_is_registry_unavailable(
    failure: Exception,
) -> None:
    profile = _profile()
    registry = FakeRegistry(profile, binding_raises=failure)
    token_provider = CountingTokenProvider()

    with pytest.raises(profile.ConfigurationError) as exc_info:
        _resolve(profile, token_provider=token_provider, http=registry)

    assert exc_info.value.code == "RegistryUnavailable"
    assert "sample-agent" in str(exc_info.value)
    assert SECRET_VALUE not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert len(registry.requests) == 1


@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError(f"timed out {SECRET_VALUE}"),
        OSError(f"connection refused {SECRET_VALUE}"),
        RuntimeError(f"boom {SECRET_VALUE}"),
    ],
    ids=["timeout", "connection", "unexpected"],
)
def test_profile__resolution_transport_failure_is_registry_unavailable(
    failure: Exception,
) -> None:
    profile = _profile()
    registry = FakeRegistry(
        profile,
        binding=_binding_rows(),
        resolution_raises=failure,
    )
    token_provider = CountingTokenProvider()

    with pytest.raises(profile.ConfigurationError) as exc_info:
        _resolve(profile, token_provider=token_provider, http=registry)

    assert exc_info.value.code == "RegistryUnavailable"
    assert "fast" in str(exc_info.value) or "sample-agent" in str(exc_info.value)
    assert SECRET_VALUE not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert len(registry.requests) == 2


def test_profile__token_provider_failure_is_registry_unauthorized_without_a_call() -> (
    None
):
    profile = _profile()
    registry = _registry(profile)
    token_provider = RaisingTokenProvider(
        RuntimeError(f"token failure carrying {M2M_TOKEN} and {SECRET_VALUE}")
    )

    with pytest.raises(profile.ConfigurationError) as exc_info:
        _resolve(profile, token_provider=token_provider, http=registry)

    assert exc_info.value.code == "RegistryUnauthorized"
    assert "sample-agent" in str(exc_info.value)
    assert M2M_TOKEN not in str(exc_info.value)
    assert SECRET_VALUE not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert token_provider.calls == 1
    assert registry.requests == []


def test_profile__empty_token_is_registry_unauthorized_without_a_call() -> None:
    profile = _profile()
    registry = _registry(profile)
    token_provider = CountingTokenProvider(token="")

    with pytest.raises(profile.ConfigurationError) as exc_info:
        _resolve(profile, token_provider=token_provider, http=registry)

    assert exc_info.value.code == "RegistryUnauthorized"
    assert "sample-agent" in str(exc_info.value)
    assert registry.requests == []


def test_profile__missing_registry_base_url_is_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GALAXY_MODEL_REGISTRY_API_URL", raising=False)
    profile = _profile()
    registry = _registry(profile)
    token_provider = CountingTokenProvider()

    with pytest.raises(profile.ConfigurationError) as exc_info:
        _resolve(
            profile,
            token_provider=token_provider,
            http=registry,
            base_url=None,
        )

    assert exc_info.value.code == "RegistryUnavailable"
    assert "GALAXY_MODEL_REGISTRY_API_URL" in str(exc_info.value)
    assert "sample-agent" in str(exc_info.value)
    assert token_provider.calls == 0
    assert registry.requests == []


def test_profile__blank_agent_name_is_agent_not_bound_without_a_call() -> None:
    profile = _profile()
    registry = _registry(profile)
    token_provider = CountingTokenProvider()

    with pytest.raises(profile.ConfigurationError) as exc_info:
        _resolve(profile, agent="   ", token_provider=token_provider, http=registry)

    assert exc_info.value.code == "AgentNotBound"
    assert token_provider.calls == 0
    assert registry.requests == []


def test_profile__secret_and_token_never_appear_in_logs_errors_or_return_values(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    profile = _profile()
    registry = _registry(profile)
    token_provider = CountingTokenProvider()

    resolved = _resolve(profile, token_provider=token_provider, http=registry)

    assert SECRET_VALUE not in resolved.model_dump_json()
    assert SECRET_VALUE not in repr(resolved)
    assert SECRET_VALUE not in str(resolved)
    assert M2M_TOKEN not in caplog.text
    assert SECRET_VALUE not in caplog.text

    failing = _registry(
        profile,
        resolution=(503, json.dumps({"message": f"body carries {SECRET_VALUE}"})),
    )
    with pytest.raises(profile.ConfigurationError) as exc_info:
        _resolve(profile, token_provider=token_provider, http=failing)

    assert SECRET_VALUE not in str(exc_info.value)
    assert SECRET_VALUE not in repr(exc_info.value)
    assert M2M_TOKEN not in str(exc_info.value)
    assert SECRET_VALUE not in caplog.text
    assert M2M_TOKEN not in caplog.text


def test_profile__resolve_profile_resolves_a_named_profile_without_a_binding_lookup() -> (
    None
):
    profile = _profile()
    registry = _registry(profile, resolution=_resolution_payload("reasoning"))
    token_provider = CountingTokenProvider()

    resolved = profile.resolve_profile(
        profile_name="reasoning",
        correlation_id=CORRELATION,
        token_provider=token_provider,
        http=registry,
        base_url=BASE_URL,
    )

    assert resolved.profileName == "reasoning"
    assert token_provider.calls == 1
    assert len(registry.requests) == 1
    request = registry.requests[0]
    assert request["method"] == "GET"
    assert request["url"] == f"{BASE_PATH}/modelProfileResolution/reasoning"
    assert request["headers"]["Authorization"] == f"Bearer {M2M_TOKEN}"
    assert request["headers"]["X-Correlation-Id"] == CORRELATION
    assert request["timeout_s"] == profile.REGISTRY_TIMEOUT_SECONDS


@pytest.mark.parametrize(
    ("status", "body", "expected_code"),
    [
        (404, json.dumps({"reason": "ProfileNotFound"}), "ProfileNotFound"),
        (
            409,
            json.dumps({"reason": "ProfileDeactivated", "message": SECRET_VALUE}),
            "ProfileDeactivated",
        ),
        (
            409,
            json.dumps({"reason": "SecretReferenceMissing", "message": SECRET_VALUE}),
            "SecretReferenceMissing",
        ),
        (401, json.dumps({"message": SECRET_VALUE}), "RegistryUnauthorized"),
        (403, json.dumps({"message": SECRET_VALUE}), "RegistryUnauthorized"),
        (503, json.dumps({"message": SECRET_VALUE}), "RegistryUnavailable"),
    ],
    ids=["not-found", "deactivated", "dangling", "401", "403", "503"],
)
def test_profile__resolve_profile_error_matrix_maps_to_the_named_configuration_error(
    status: int, body: str, expected_code: str
) -> None:
    profile = _profile()
    registry = _registry(profile, resolution=(status, body))
    token_provider = CountingTokenProvider()

    with pytest.raises(profile.ConfigurationError) as exc_info:
        profile.resolve_profile(
            profile_name="fast",
            correlation_id=CORRELATION,
            token_provider=token_provider,
            http=registry,
            base_url=BASE_URL,
        )

    assert exc_info.value.code == expected_code
    assert "fast" in str(exc_info.value)
    assert SECRET_VALUE not in str(exc_info.value)
    assert SECRET_VALUE not in repr(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert len(registry.requests) == 1


def test_profile__resolve_profile_requires_a_profile_name() -> None:
    profile = _profile()
    registry = _registry(profile)
    token_provider = CountingTokenProvider()

    with pytest.raises(profile.ConfigurationError) as exc_info:
        profile.resolve_profile(
            profile_name="   ",
            correlation_id=CORRELATION,
            token_provider=token_provider,
            http=registry,
            base_url=BASE_URL,
        )

    assert exc_info.value.code == "ProfileNotFound"
    assert registry.requests == []
    assert token_provider.calls == 0


def test_profile__resolve_profile_token_failure_is_registry_unauthorized_without_a_call() -> (
    None
):
    profile = _profile()
    registry = _registry(profile)
    token_provider = RaisingTokenProvider(
        RuntimeError(f"token failure carrying {M2M_TOKEN} and {SECRET_VALUE}")
    )

    with pytest.raises(profile.ConfigurationError) as exc_info:
        profile.resolve_profile(
            profile_name="fast",
            correlation_id=CORRELATION,
            token_provider=token_provider,
            http=registry,
            base_url=BASE_URL,
        )

    assert exc_info.value.code == "RegistryUnauthorized"
    assert "fast" in str(exc_info.value)
    assert M2M_TOKEN not in str(exc_info.value)
    assert SECRET_VALUE not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert token_provider.calls == 1
    assert registry.requests == []
