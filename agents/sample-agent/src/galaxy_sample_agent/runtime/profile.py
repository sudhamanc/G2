"""Per-request model-registry binding lookup and profile resolution (task 2.2).

For every request the runtime determines its effective profile from the model
registry (design › Profile resolution to LiteLLM): it reads the agent's
``agentModelBinding`` (zero rows ⇒ ``AgentNotBound``), then resolves the bound
profile through ``modelProfileResolution`` and maps the registry's failures to
the named configuration errors. Nothing about the binding or the profile is
cached between requests, so a rebind or deactivation applies on the next
request (spec: Profile and binding changes take effect on the next request;
threat-model T-10).

Both registry calls carry the runtime M2M bearer and the request's
``X-Correlation-Id``. Configuration errors name only the agent/profile (and
for secrets, the reference identifier) — never a response body, URL, token or
credential value.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field

from galaxy_sample_agent.runtime import m2m

__all__ = [
    "CONFIGURATION_ERROR_CODES",
    "REGISTRY_TIMEOUT_SECONDS",
    "ConfigurationError",
    "HttpTransport",
    "RegistryResponse",
    "ResolvedProfile",
    "resolve_agent_profile",
    "resolve_profile",
]

#: Bound each model-registry request.
REGISTRY_TIMEOUT_SECONDS = 5.0

#: The model-registry contract's base path (contracts/openapi/model-registry.yaml).
_BASE_PATH = "/tmf-api/modelRegistryManagement/v1"

#: Configuration-error codes produced by this module (design › Error model).
CONFIGURATION_ERROR_CODES = frozenset(
    {
        "AgentNotBound",
        "ProfileNotFound",
        "ProfileDeactivated",
        "SecretReferenceMissing",
        "RegistryUnavailable",
        "RegistryUnauthorized",
    }
)


class ConfigurationError(Exception):
    """A runtime configuration error.

    ``code`` is one of the named configuration-error codes and the message
    names the agent or profile only (never a credential, URL or body).
    """

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass(frozen=True)
class RegistryResponse:
    """The model-registry HTTP result returned by an injected transport."""

    status: int
    body: str


HttpTransport = Callable[[str, str, Mapping[str, str], float], RegistryResponse]


class _BindingRow(BaseModel):
    """One ``agentModelBinding`` row (only the fields the runtime reads)."""

    model_config = ConfigDict(extra="ignore")

    agent: str = Field(min_length=1)
    profileName: str = Field(min_length=1)


class ResolvedProfile(BaseModel):
    """The runtime configuration returned by ``modelProfileResolution``."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    profileName: str = Field(min_length=1)
    provider: str = Field(min_length=1)
    baseUrl: str = Field(min_length=1)
    modelId: str = Field(min_length=1)
    authType: str = Field(min_length=1)
    secretReference: str = Field(min_length=1)
    timeoutSeconds: int = Field(ge=1)
    maxTokens: int = Field(ge=1)
    fallbackProfileName: str | None = None
    resolvedAt: str | None = None


def _default_http_transport(
    method: str, url: str, headers: Mapping[str, str], timeout_s: float
) -> RegistryResponse:
    """Production transport: one bounded ``urllib`` HTTPS request."""
    request = urllib.request.Request(url, headers=dict(headers), method=method)
    status = 0
    body = ""
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            status = int(response.status)
            body = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        try:
            body = exc.read().decode("utf-8", errors="replace")
        finally:
            exc.close()
    return RegistryResponse(status=status, body=body)


def _send(
    transport: HttpTransport,
    url: str,
    headers: Mapping[str, str],
    timeout_s: float,
    *,
    failure_message: str,
) -> RegistryResponse:
    """Perform one GET, mapping any transport failure to ``RegistryUnavailable``."""
    failed = False
    response: Any = None
    try:
        response = transport("GET", url, headers, timeout_s)
    except Exception:  # noqa: BLE001 — every transport failure maps to the code
        failed = True
    if (
        failed
        or not isinstance(response, RegistryResponse)
        or not isinstance(response.status, int)
        or not isinstance(response.body, str)
    ):
        raise ConfigurationError("RegistryUnavailable", failure_message)
    return response


def _parse_binding_rows(body: str, *, failure_message: str) -> list[_BindingRow]:
    """Parse the binding collection; a malformed response is not a binding."""
    rows: list[_BindingRow] = []
    failed = False
    try:
        payload = json.loads(body)
        if not isinstance(payload, list):
            failed = True
        else:
            for item in payload:
                rows.append(_BindingRow.model_validate(item))
    except (TypeError, ValueError):
        failed = True
    if failed:
        raise ConfigurationError("RegistryUnavailable", failure_message)
    return rows


def _parse_resolved_profile(body: str, *, failure_message: str) -> ResolvedProfile:
    """Parse the resolution payload into the typed runtime configuration."""
    resolved: ResolvedProfile | None = None
    try:
        resolved = ResolvedProfile.model_validate_json(body)
    except ValueError:
        resolved = None
    if resolved is None:
        raise ConfigurationError("RegistryUnavailable", failure_message)
    return resolved


def _error_reason(body: str) -> str | None:
    """The TMF ``reason`` of a registry error body, or ``None`` when unreadable."""
    payload: Any = None
    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        reason = payload.get("reason")
        if isinstance(reason, str):
            return reason
    return None


def _prepare(
    *,
    correlation_id: str,
    token_provider: Callable[[], str] | None,
    http: HttpTransport | None,
    base_url: str | None,
    timeout_s: float,
    subject: str,
) -> tuple[HttpTransport, str, dict[str, str]]:
    """Validate configuration, obtain the M2M token and build request headers."""
    registry_url = (
        base_url
        if base_url is not None
        else os.environ.get("GALAXY_MODEL_REGISTRY_API_URL", "")
    ).rstrip("/")
    if not registry_url:
        raise ConfigurationError(
            "RegistryUnavailable",
            f"GALAXY_MODEL_REGISTRY_API_URL is not configured to resolve {subject}",
        )

    transport: HttpTransport = http if http is not None else _default_http_transport
    provider = (
        token_provider if token_provider is not None else m2m.m2m_token_provider()
    )

    token_failed = False
    token = ""
    try:
        token = provider()
    except Exception:  # noqa: BLE001 — map every token-provider failure to the code
        token_failed = True
    if token_failed or not isinstance(token, str) or not token:
        raise ConfigurationError(
            "RegistryUnauthorized",
            f"model registry authentication failed for {subject}",
        )

    return (
        transport,
        registry_url,
        {
            "Authorization": f"Bearer {token}",
            "X-Correlation-Id": correlation_id,
            "Accept": "application/json",
        },
    )


def _resolve_with_headers(
    transport: HttpTransport,
    registry_url: str,
    headers: Mapping[str, str],
    timeout_s: float,
    *,
    profile_name: str,
    agent: str | None,
) -> ResolvedProfile:
    """Call ``modelProfileResolution`` and map its failures to the named codes."""
    subject = f"model profile '{profile_name}'"
    if agent is not None:
        subject = f"{subject} for agent '{agent}'"
    resolution_message = f"model registry unavailable while resolving {subject}"
    resolution_url = (
        f"{registry_url}{_BASE_PATH}/modelProfileResolution/"
        f"{quote(profile_name, safe='')}"
    )
    resolution_response = _send(
        transport,
        resolution_url,
        headers,
        timeout_s,
        failure_message=resolution_message,
    )
    if resolution_response.status in (401, 403):
        raise ConfigurationError(
            "RegistryUnauthorized",
            f"model registry call was not authorized while resolving {subject}",
        )
    if resolution_response.status == 404:
        raise ConfigurationError("ProfileNotFound", f"{subject} was not found")
    if resolution_response.status == 409:
        reason = _error_reason(resolution_response.body)
        if reason == "ProfileDeactivated":
            raise ConfigurationError("ProfileDeactivated", f"{subject} is deactivated")
        if reason == "SecretReferenceMissing":
            raise ConfigurationError(
                "SecretReferenceMissing",
                f"{subject} references a missing secret reference",
            )
        raise ConfigurationError("RegistryUnavailable", resolution_message)
    if resolution_response.status != 200:
        raise ConfigurationError("RegistryUnavailable", resolution_message)
    return _parse_resolved_profile(
        resolution_response.body, failure_message=resolution_message
    )


def resolve_agent_profile(
    *,
    agent: str,
    correlation_id: str,
    token_provider: Callable[[], str] | None = None,
    http: HttpTransport | None = None,
    base_url: str | None = None,
    timeout_s: float = REGISTRY_TIMEOUT_SECONDS,
) -> ResolvedProfile:
    """Determine the agent's effective profile from the model registry.

    Every call performs the binding lookup and the resolution anew (no
    cross-request cache). Failures raise :class:`ConfigurationError` with the
    named configuration-error code and no model call.
    """
    if not isinstance(agent, str) or not agent.strip():
        raise ConfigurationError(
            "AgentNotBound", "an agent name is required to look up a binding"
        )

    transport, registry_url, headers = _prepare(
        correlation_id=correlation_id,
        token_provider=token_provider,
        http=http,
        base_url=base_url,
        timeout_s=timeout_s,
        subject=f"agent '{agent}'",
    )

    binding_message = (
        f"model registry unavailable while looking up the binding for agent '{agent}'"
    )
    binding_url = (
        f"{registry_url}{_BASE_PATH}/agentModelBinding"
        f"?agent={quote(agent, safe='')}&limit=1"
    )
    binding_response = _send(
        transport, binding_url, headers, timeout_s, failure_message=binding_message
    )
    if binding_response.status in (401, 403):
        raise ConfigurationError(
            "RegistryUnauthorized",
            f"model registry call was not authorized for agent '{agent}'",
        )
    if binding_response.status != 200:
        raise ConfigurationError("RegistryUnavailable", binding_message)
    rows = _parse_binding_rows(
        binding_response.body,
        failure_message=(
            "model registry returned an invalid binding lookup response "
            f"for agent '{agent}'"
        ),
    )
    if not rows:
        raise ConfigurationError(
            "AgentNotBound", f"agent '{agent}' has no agent model binding"
        )
    return _resolve_with_headers(
        transport,
        registry_url,
        headers,
        timeout_s,
        profile_name=rows[0].profileName,
        agent=agent,
    )


def resolve_profile(
    *,
    profile_name: str,
    correlation_id: str,
    agent: str | None = None,
    token_provider: Callable[[], str] | None = None,
    http: HttpTransport | None = None,
    base_url: str | None = None,
    timeout_s: float = REGISTRY_TIMEOUT_SECONDS,
) -> ResolvedProfile:
    """Resolve one named profile (the fallback-resolution path, no binding lookup)."""
    if not isinstance(profile_name, str) or not profile_name.strip():
        raise ConfigurationError("ProfileNotFound", "a profile name is required")
    transport, registry_url, headers = _prepare(
        correlation_id=correlation_id,
        token_provider=token_provider,
        http=http,
        base_url=base_url,
        timeout_s=timeout_s,
        subject=f"profile '{profile_name}'",
    )
    return _resolve_with_headers(
        transport,
        registry_url,
        headers,
        timeout_s,
        profile_name=profile_name,
        agent=agent,
    )
