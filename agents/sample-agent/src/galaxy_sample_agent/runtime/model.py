"""LiteLLM model construction from the resolved profile and one-hop fallback.

Design › Profile resolution to LiteLLM › LiteLLM mapping and fallback loop.
"""

from __future__ import annotations

import ipaddress
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlencode, urlsplit

import openai
from aws_lambda_powertools import Logger, Metrics
from google.adk.models.lite_llm import LiteLlm
from litellm.exceptions import (
    APIConnectionError,
    BadGatewayError,
    InternalServerError,
    RateLimitError,
    ServiceUnavailableError,
    Timeout,
)
from pydantic import SecretStr

from galaxy_sample_agent.runtime import profile as profile_module
from galaxy_sample_agent.runtime import secrets_cache

__all__ = [
    "ALLOWED_AUTH_HOSTS",
    "AUTH_TYPES",
    "FALLBACK_FAILED_METRIC",
    "FALLBACK_LOG_EVENT",
    "FALLBACK_USED_METRIC",
    "OAUTH_TOKEN_TIMEOUT_SECONDS",
    "PROVIDER_ALIASES",
    "ModelRunOutcome",
    "TokenEndpointResponse",
    "TokenHttpTransport",
    "build_model",
    "classify_provider_failure",
    "model_string",
    "reset_oauth_token_cache",
    "run_with_fallback",
    "validate_provider_url",
]

#: Provider aliases of the design's LiteLLM mapping table (identity otherwise).
PROVIDER_ALIASES: Final[Mapping[str, str]] = {
    "google": "gemini",
    "vertex": "vertex_ai",
    "azure_openai": "azure",
}

#: The profile auth types the runtime knows how to build a credential for.
AUTH_TYPES: Final[frozenset[str]] = frozenset({"apiKey", "oauth2ClientCredentials"})

#: Default port when a provider URL names none.
_DEFAULT_PORT: Final[int] = 443

#: OAuth client-credentials exchange timeout (design › Profile resolution to LiteLLM).
OAUTH_TOKEN_TIMEOUT_SECONDS: Final[float] = 10.0

#: A cached OAuth token expires this many seconds before ``expires_in`` elapses.
_OAUTH_TOKEN_EXPIRY_SKEW_SECONDS: Final[int] = 60

#: Well-known OAuth token hosts accepted besides the profile ``baseUrl`` host
#: (the admin-written tokenUrl host must be the baseUrl host or one of these).
ALLOWED_AUTH_HOSTS: Final[frozenset[str]] = frozenset(
    {
        "login.microsoftonline.com",
        "login.microsoft.com",
        "accounts.google.com",
        "oauth2.googleapis.com",
        "auth.openai.com",
    }
)

#: In-memory OAuth access-token cache: ``(token_url, client_id) -> (token, expires_at)``.
_token_cache: dict[tuple[str, str], tuple[str, float]] = {}
_token_lock = threading.Lock()

#: The explicit deny prefix — 6to4: its embedded IPv4 can carry a blocked
#: address while passing every ``ipaddress`` property check.
_DENY_6TO4: Final = ipaddress.ip_network("2002::/16")


@dataclass(frozen=True)
class TokenEndpointResponse:
    """The OAuth token endpoint HTTP result returned by an injected transport."""

    status: int
    body: str


#: ``(url, headers, form, timeout_s) -> TokenEndpointResponse``.
TokenHttpTransport = Callable[
    [str, Mapping[str, str], Mapping[str, str], float], TokenEndpointResponse
]

#: ``socket.getaddrinfo`` shape — injectable for tests.
Resolver = Callable[[str, int], list[tuple[Any, ...]]]

#: ``(secret_reference) -> SecretString`` (raw value or JSON object text).
SecretReader = Callable[[str], str | SecretStr]
Clock = Callable[[], float]

#: Structured log record emitted on every fallback attempt (design › Fallback loop).
FALLBACK_LOG_EVENT: Final[str] = "model_fallback_used"
FALLBACK_USED_METRIC: Final[str] = "ModelFallbackUsed"
FALLBACK_FAILED_METRIC: Final[str] = "ModelFallbackFailed"

_logger = Logger(service="sample-agent")
_metrics = Metrics(namespace="Galaxy", service="sample-agent")


def model_string(provider: str, model_id: str) -> str:
    """The LiteLLM model string for a resolved profile.

    ``f"{provider_lower}/{modelId}"`` with the provider aliases applied; a
    ``modelId`` that already contains ``/`` is used verbatim.
    """
    if "/" in model_id:
        return model_id
    aliased = PROVIDER_ALIASES.get(provider.lower(), provider.lower())
    return f"{aliased}/{model_id}"


def _config_error(profile_name: str, detail: str) -> profile_module.ConfigurationError:
    return profile_module.ConfigurationError(
        "ModelProviderConfigError", f"model profile '{profile_name}': {detail}"
    )


def _validate_resolved_ip(ip_str: str, *, field: str, profile_name: str) -> None:
    """Reject a resolved address in any blocked range (advisory A-2).

    Mirrors the delivered ``testModelProfile`` guard: private, loopback,
    link-local (including the cloud metadata address), reserved, multicast,
    unspecified, the 6to4 prefix and IPv4-mapped forms. The message names the
    rejected property only, never the address.
    """
    parsed: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        parsed = ipaddress.ip_address(ip_str)
    except ValueError:
        parsed = None
    if parsed is None:
        raise _config_error(profile_name, f"{field} resolved to a non-address value")
    ip = parsed
    if ip.version == 6:
        if ip in _DENY_6TO4:
            raise _config_error(
                profile_name, f"{field} resolves to a denied 6to4 address range"
            )
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            _validate_resolved_ip(str(mapped), field=field, profile_name=profile_name)
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    ):
        raise _config_error(
            profile_name, f"{field} resolves to a blocked address range"
        )


def _as_ip_literal(hostname: str) -> str | None:
    """Return the literal when ``hostname`` is an IP address, else ``None``."""
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        return None
    return hostname


def validate_provider_url(
    url: str,
    *,
    field: str,
    profile_name: str,
    resolver: Resolver | None = None,
) -> tuple[str, int]:
    """Validate an admin-supplied provider URL before any outbound call.

    https only, no userinfo, a valid host and port, and every resolved
    address outside the blocked ranges (resolve-and-reject before any
    provider call — advisory A-2, threat-model T-6). Returns the validated
    ``(hostname, port)``. Failures raise ``ModelProviderConfigError``.
    """
    parts: Any = None
    try:
        parts = urlsplit(url)
    except ValueError:
        parts = None
    if parts is None:
        raise _config_error(profile_name, f"{field} is not a valid URL")
    if parts.scheme != "https":
        raise _config_error(profile_name, f"{field} must use https")
    if (
        parts.username is not None
        or parts.password is not None
        or "@" in (parts.netloc or "")
    ):
        raise _config_error(profile_name, f"{field} must not carry userinfo")
    if not parts.hostname:
        raise _config_error(profile_name, f"{field} carries no host")
    raw_port: int | None = None
    port_parse_failed = False
    try:
        raw_port = parts.port
    except ValueError:
        port_parse_failed = True
    if port_parse_failed:
        raise _config_error(profile_name, f"{field} has an invalid port")
    port = raw_port if raw_port is not None else _DEFAULT_PORT
    if not 1 <= port <= 65535:
        raise _config_error(profile_name, f"{field} has an invalid port")

    hostname = parts.hostname.lower()
    literal = _as_ip_literal(hostname)
    if literal is not None:
        _validate_resolved_ip(literal, field=field, profile_name=profile_name)
        return hostname, port

    resolve: Resolver = resolver if resolver is not None else socket.getaddrinfo
    infos: list[tuple[Any, ...]] = []
    resolve_failed = False
    try:
        infos = resolve(hostname, port)
    except (socket.gaierror, OSError):
        resolve_failed = True
    if resolve_failed:
        raise _config_error(profile_name, f"{field} hostname does not resolve")
    if not infos:
        raise _config_error(profile_name, f"{field} hostname resolves to no addresses")
    for info in infos:
        sockaddr = info[4]
        _validate_resolved_ip(str(sockaddr[0]), field=field, profile_name=profile_name)
    return hostname, port


def _read_credential(reference: str, profile_name: str, reader: SecretReader) -> str:
    """Fetch the credential for ``reference``, mapping store failures to codes."""
    failure_code: str | None = None
    raw: Any = None
    try:
        raw = reader(reference)
    except secrets_cache.SecretFetchError as exc:
        failure_code = exc.code
    except Exception:  # noqa: BLE001 — name only the configuration code
        failure_code = "SecretStoreUnavailable"
    if failure_code is None and isinstance(raw, (str, SecretStr)):
        return raw.get_secret_value() if isinstance(raw, SecretStr) else raw
    if failure_code is None:
        failure_code = "SecretStoreUnavailable"
    raise profile_module.ConfigurationError(
        failure_code,
        f"secret reference '{reference}' for model profile '{profile_name}' "
        "could not be fetched",
    )


def _api_key_from_secret(secret_text: str, profile_name: str) -> str:
    """Resolve the ``apiKey`` credential from the raw or JSON secret value."""
    if not secret_text.strip():
        raise _config_error(profile_name, "the api key secret is empty")
    payload: Any
    try:
        payload = json.loads(secret_text)
    except ValueError:
        return secret_text
    if isinstance(payload, str):
        if payload:
            return payload
        raise _config_error(profile_name, "the api key secret is empty")
    if not isinstance(payload, dict):
        raise _config_error(profile_name, "the api key secret is not a JSON object")
    value = payload.get("apiKey")
    if value is None:
        value = payload.get("api_key")
    if not isinstance(value, str) or not value:
        raise _config_error(profile_name, "the api key secret carries no usable apiKey")
    return value


def _default_secrets_reader(reference: str) -> str:
    return secrets_cache.get_secret_value(reference).get_secret_value()


@dataclass(frozen=True)
class _OAuthSecret:
    """The parsed ``oauth2ClientCredentials`` secret fields."""

    client_id: str
    client_secret: SecretStr
    token_url: str
    scope: str | None


def _parse_oauth_secret(secret_text: str, profile_name: str) -> _OAuthSecret:
    """Parse the OAuth secret JSON; malformed content is a config error."""
    payload: Any = None
    parsed = False
    try:
        payload = json.loads(secret_text)
        parsed = True
    except ValueError:
        parsed = False
    if not parsed or not isinstance(payload, dict):
        raise _config_error(
            profile_name, "the OAuth credential secret is not a JSON object"
        )

    def _required_string(key: str) -> str:
        value = payload.get(key)
        if not isinstance(value, str) or not value:
            raise _config_error(
                profile_name, f"the OAuth credential secret carries no usable {key}"
            )
        return value

    scope_value = payload.get("scope")
    scope: str | None = None
    if scope_value is not None:
        if not isinstance(scope_value, str) or not scope_value:
            raise _config_error(
                profile_name, "the OAuth credential secret carries an invalid scope"
            )
        scope = scope_value
    return _OAuthSecret(
        client_id=_required_string("clientId"),
        client_secret=SecretStr(_required_string("clientSecret")),
        token_url=_required_string("tokenUrl"),
        scope=scope,
    )


def _default_token_transport(
    url: str,
    headers: Mapping[str, str],
    form: Mapping[str, str],
    timeout_s: float,
) -> TokenEndpointResponse:
    """Production token transport: one bounded form-encoded POST."""
    data = urlencode(form).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, headers=dict(headers), method="POST"
    )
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
    return TokenEndpointResponse(status=status, body=body)


def _exchange_oauth_token(
    secret: _OAuthSecret,
    *,
    profile_name: str,
    token_transport: TokenHttpTransport | None,
) -> tuple[str, int]:
    """Perform one client-credentials exchange; return ``(access_token, expires_in)``.

    The form body carries the client secret but the result is reported only
    as an error naming the profile — never the secret, request or body.
    """
    form: dict[str, str] = {
        "grant_type": "client_credentials",
        "client_id": secret.client_id,
        "client_secret": secret.client_secret.get_secret_value(),
    }
    if secret.scope is not None:
        form["scope"] = secret.scope
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
    }
    transport = (
        token_transport if token_transport is not None else _default_token_transport
    )
    response: Any = None
    transport_failed = False
    try:
        response = transport(
            secret.token_url, headers, form, OAUTH_TOKEN_TIMEOUT_SECONDS
        )
    except Exception:  # noqa: BLE001 — name only the configuration code
        transport_failed = True
    if transport_failed or not isinstance(response, TokenEndpointResponse):
        raise _config_error(profile_name, "the OAuth token endpoint did not answer")
    if response.status != 200:
        raise _config_error(
            profile_name,
            f"the OAuth token endpoint refused the credential exchange "
            f"(status {response.status})",
        )
    payload: Any = None
    parsed = False
    try:
        payload = json.loads(response.body)
        parsed = True
    except ValueError:
        parsed = False
    if not parsed or not isinstance(payload, dict):
        raise _config_error(
            profile_name, "the OAuth token endpoint returned an invalid response"
        )
    access_token = payload.get("access_token")
    expires_in = payload.get("expires_in")
    if not isinstance(access_token, str) or not access_token:
        raise _config_error(
            profile_name, "the OAuth token endpoint returned no access token"
        )
    if not isinstance(expires_in, int) or isinstance(expires_in, bool):
        raise _config_error(
            profile_name, "the OAuth token endpoint returned no token lifetime"
        )
    return access_token, expires_in


def _oauth_access_token(
    secret_text: str,
    *,
    profile_name: str,
    base_host: str,
    resolver: Resolver | None,
    token_transport: TokenHttpTransport | None,
    clock: Clock,
    extra_allowed_auth_hosts: Sequence[str],
) -> str:
    """The OAuth access token for an ``oauth2ClientCredentials`` profile.

    The token is cached in memory until ``expires_in - 60 s``; the client
    secret is sent only in the exchange form body.
    """
    secret = _parse_oauth_secret(secret_text, profile_name)
    token_host, _ = validate_provider_url(
        secret.token_url, field="tokenUrl", profile_name=profile_name, resolver=resolver
    )
    allowed_auth_hosts = ALLOWED_AUTH_HOSTS | frozenset(
        h.lower() for h in extra_allowed_auth_hosts
    )
    if token_host != base_host and token_host not in allowed_auth_hosts:
        raise _config_error(
            profile_name,
            "tokenUrl host must be the baseUrl host or an allowlisted auth host",
        )

    key = (secret.token_url, secret.client_id)
    now = clock()
    with _token_lock:
        cached = _token_cache.get(key)
        if cached is not None and cached[1] > now:
            return cached[0]

    access_token, expires_in = _exchange_oauth_token(
        secret, profile_name=profile_name, token_transport=token_transport
    )
    expires_at = now + expires_in - _OAUTH_TOKEN_EXPIRY_SKEW_SECONDS
    if expires_at > now:
        with _token_lock:
            _token_cache[key] = (access_token, expires_at)
    return access_token


def reset_oauth_token_cache() -> None:
    """Drop the process OAuth token cache (test teardown)."""
    with _token_lock:
        _token_cache.clear()


def build_model(
    resolved: profile_module.ResolvedProfile,
    *,
    secrets_reader: SecretReader | None = None,
    resolver: Resolver | None = None,
    token_transport: TokenHttpTransport | None = None,
    clock: Clock = time.monotonic,
    extra_allowed_auth_hosts: Sequence[str] = (),
) -> LiteLlm:
    """Build a fresh ADK ``LiteLlm`` model for one resolved profile.

    The model is built per request and never cached; the credential is held
    in memory only and never logged. The ``baseUrl`` (and any OAuth
    ``tokenUrl``) is validated before any provider call; failures raise the
    named ``ModelProviderConfigError`` (or the secret-fetch code) with no
    model call.
    """
    profile_name = resolved.profileName
    if resolved.authType not in AUTH_TYPES:
        raise _config_error(
            profile_name,
            f"auth type '{resolved.authType}' is not supported",
        )
    base_host, _ = validate_provider_url(
        resolved.baseUrl, field="baseUrl", profile_name=profile_name, resolver=resolver
    )

    reader = secrets_reader if secrets_reader is not None else _default_secrets_reader
    secret_text = _read_credential(resolved.secretReference, profile_name, reader)

    if resolved.authType == "oauth2ClientCredentials":
        api_key = _oauth_access_token(
            secret_text,
            profile_name=profile_name,
            base_host=base_host,
            resolver=resolver,
            token_transport=token_transport,
            clock=clock,
            extra_allowed_auth_hosts=extra_allowed_auth_hosts,
        )
    else:
        api_key = _api_key_from_secret(secret_text, profile_name)
    return LiteLlm(
        model=model_string(resolved.provider, resolved.modelId),
        api_base=resolved.baseUrl,
        api_key=api_key,
        timeout=resolved.timeoutSeconds,
        max_tokens=resolved.maxTokens,
    )


@dataclass(frozen=True)
class ModelRunOutcome[T]:
    """Result of a model call, with the profile actually used."""

    result: T
    profile_name: str
    fallback_used: bool


def _status_code(exc: BaseException) -> int | None:
    """The HTTP status of a LiteLLM/OpenAI error, when it carries one."""
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    return None


def classify_provider_failure(exc: BaseException) -> str | None:
    """Classify a model-call exception for the one-hop fallback.

    Provider-side failures that may use the fallback: ``timeout``
    (``Timeout``/``APITimeoutError``/``TimeoutError``), ``connection``
    (``APIConnectionError``), ``rate_limited`` (HTTP 429) and
    ``provider_error`` (HTTP 5xx). Anything else — 400/401/403/404,
    ``AuthenticationError``, ``PermissionDeniedError``, ``BadRequestError``,
    ``NotFoundError``, ``ContextWindowExceededError`` or an unknown error —
    returns ``None`` and never triggers a fallback.
    """
    if isinstance(exc, (TimeoutError, Timeout, openai.APITimeoutError)):
        return "timeout"
    if isinstance(exc, (openai.APIConnectionError, APIConnectionError)):
        return "connection"
    status = _status_code(exc)
    if isinstance(exc, RateLimitError) or status == 429:
        return "rate_limited"
    if isinstance(
        exc,
        (
            InternalServerError,
            ServiceUnavailableError,
            BadGatewayError,
        ),
    ) or (status is not None and status >= 500):
        return "provider_error"
    return None


def _publish_metrics(
    *,
    dimensions: Mapping[str, str],
    metrics: Sequence[tuple[str, str, float]],
) -> None:
    """Publish one EMF metric set and clear the provider state after it.

    Powertools writes EMF only when a metric set is flushed (the runtime is a
    container, not a decorated Lambda handler). ``flush_metrics`` emits the
    set and clears the provider's metric and dimension state, so nothing leaks
    into the next emission in a warm container; metric emission is best-effort
    and never fails the call. The metrics object is a seam: the production
    Powertools provider implements the flush/clear contract, while an injected
    recording double that only records calls is tolerated.
    """
    flush_metrics = getattr(_metrics, "flush_metrics", None)
    clear_metrics = getattr(_metrics, "clear_metrics", None)
    try:
        for name, dimension_value in dimensions.items():
            _metrics.add_dimension(name, dimension_value)
        for metric_name, unit, metric_value in metrics:
            _metrics.add_metric(metric_name, unit, metric_value)
        if callable(flush_metrics):
            flush_metrics()
    except Exception as exc:  # noqa: BLE001 — metrics never fail the call
        _logger.warning(
            "metric_emission_failed",
            extra={
                "metric_namespace": "Galaxy",
                "error_type": type(exc).__name__,
            },
        )
    finally:
        if callable(clear_metrics):
            clear_metrics()


def _emit_fallback_observability(
    *,
    agent: str,
    correlation_id: str,
    primary_profile: str,
    fallback_profile: str,
    primary_error_category: str,
    result: str,
) -> None:
    """Emit the ``model_fallback_used`` log record and the EMF metrics.

    ``ModelFallbackUsed`` counts every fallback attempt and
    ``ModelFallbackFailed`` counts a failed one (unresolvable fallback or a
    failed fallback call). No token, credential, URL or provider message is
    included.
    """
    metric_set: list[tuple[str, str, float]] = [(FALLBACK_USED_METRIC, "Count", 1)]
    if result != "ok":
        metric_set.append((FALLBACK_FAILED_METRIC, "Count", 1))
    _publish_metrics(
        dimensions={
            "Agent": agent,
            "PrimaryProfile": primary_profile,
            "FallbackProfile": fallback_profile,
        },
        metrics=metric_set,
    )
    _logger.info(
        FALLBACK_LOG_EVENT,
        extra={
            "event": FALLBACK_LOG_EVENT,
            "agent": agent,
            "correlation_id": correlation_id,
            "primary_profile": primary_profile,
            "fallback_profile": fallback_profile,
            "primary_error_category": primary_error_category,
            "result": result,
        },
    )


def run_with_fallback[T](
    *,
    profile: profile_module.ResolvedProfile,
    invoke: Callable[[LiteLlm], T],
    agent: str,
    correlation_id: str,
    resolve_fallback: Callable[[str], profile_module.ResolvedProfile] | None = None,
    secrets_reader: SecretReader | None = None,
    resolver: Resolver | None = None,
    token_transport: TokenHttpTransport | None = None,
    clock: Clock = time.monotonic,
    extra_allowed_auth_hosts: Sequence[str] = (),
) -> ModelRunOutcome[T]:
    """Call the primary model and apply the one-hop fallback on provider failure.

    The primary model is built fresh from the resolved profile and ``invoke``
    is called with it. Only a provider-side error or timeout (see
    :func:`classify_provider_failure`) with a declared ``fallbackProfileName``
    moves to the fallback: the fallback profile is resolved through the
    registry resolution operation (no cache), its credential is fetched and
    the request is retried once. A rejected request or a configuration error
    never falls back; an unresolvable fallback raises
    ``FallbackProfileUnresolvable`` naming both reasons with no fallback
    call; a failed fallback raises ``ModelProviderUnavailable`` with both
    attempts' reasons and never walks a third profile.
    """
    primary_name = profile.profileName
    primary_model = build_model(
        profile,
        secrets_reader=secrets_reader,
        resolver=resolver,
        token_transport=token_transport,
        clock=clock,
        extra_allowed_auth_hosts=extra_allowed_auth_hosts,
    )

    primary_error: BaseException | None = None
    try:
        primary_result = invoke(primary_model)
    except Exception as exc:  # noqa: BLE001 — classified below
        primary_error = exc
    else:
        return ModelRunOutcome(
            result=primary_result, profile_name=primary_name, fallback_used=False
        )
    assert primary_error is not None

    category = classify_provider_failure(primary_error)
    if category is None:
        raise profile_module.ConfigurationError(
            "ModelProviderConfigError",
            f"model provider rejected the call for profile '{primary_name}'; "
            "no fallback was attempted",
        )

    fallback_name = profile.fallbackProfileName
    if fallback_name is None or not fallback_name.strip():
        raise profile_module.ConfigurationError(
            "ModelProviderUnavailable",
            f"model provider for profile '{primary_name}' failed ({category}) "
            "and no fallback profile is declared",
        )

    resolve_fn = (
        resolve_fallback
        if resolve_fallback is not None
        else lambda name: profile_module.resolve_profile(
            profile_name=name, correlation_id=correlation_id
        )
    )
    fallback_profile: profile_module.ResolvedProfile | None = None
    fallback_failure: str | None = None
    resolved = False
    try:
        fallback_profile = resolve_fn(fallback_name)
        resolved = fallback_profile is not None
    except profile_module.ConfigurationError as exc:
        fallback_failure = (
            f"model profile '{fallback_name}' failed with {exc.code}: {exc.message}"
        )
    except Exception:  # noqa: BLE001 — name only the configuration code
        fallback_failure = (
            f"model profile '{fallback_name}' is unavailable: the model registry "
            "could not resolve it"
        )
    if fallback_profile is None or not resolved:
        _emit_fallback_observability(
            agent=agent,
            correlation_id=correlation_id,
            primary_profile=primary_name,
            fallback_profile=fallback_name,
            primary_error_category=category,
            result="failed",
        )
        raise profile_module.ConfigurationError(
            "FallbackProfileUnresolvable",
            f"model provider for profile '{primary_name}' failed ({category}); "
            f"fallback profile '{fallback_name}' could not be resolved: "
            f"{fallback_failure}",
        )

    fallback_failure = None
    fallback_model: LiteLlm | None = None
    try:
        fallback_model = build_model(
            fallback_profile,
            secrets_reader=secrets_reader,
            resolver=resolver,
            token_transport=token_transport,
            clock=clock,
            extra_allowed_auth_hosts=extra_allowed_auth_hosts,
        )
    except profile_module.ConfigurationError as exc:
        fallback_failure = (
            f"model profile '{fallback_profile.profileName}' failed with "
            f"{exc.code}: {exc.message}"
        )
    if fallback_model is None:
        _emit_fallback_observability(
            agent=agent,
            correlation_id=correlation_id,
            primary_profile=primary_name,
            fallback_profile=fallback_name,
            primary_error_category=category,
            result="failed",
        )
        raise profile_module.ConfigurationError(
            "FallbackProfileUnresolvable",
            f"model provider for profile '{primary_name}' failed ({category}); "
            f"fallback profile '{fallback_name}' could not be resolved: "
            f"{fallback_failure}",
        )

    fallback_error: BaseException | None = None
    try:
        fallback_result = invoke(fallback_model)
    except Exception as exc:  # noqa: BLE001 — classified below
        fallback_error = exc
    else:
        _emit_fallback_observability(
            agent=agent,
            correlation_id=correlation_id,
            primary_profile=primary_name,
            fallback_profile=fallback_profile.profileName,
            primary_error_category=category,
            result="ok",
        )
        return ModelRunOutcome(
            result=fallback_result,
            profile_name=fallback_profile.profileName,
            fallback_used=True,
        )

    fallback_category = (
        classify_provider_failure(fallback_error)
        if fallback_error is not None
        else None
    )
    _emit_fallback_observability(
        agent=agent,
        correlation_id=correlation_id,
        primary_profile=primary_name,
        fallback_profile=fallback_profile.profileName,
        primary_error_category=category,
        result="failed",
    )
    if fallback_category is None:
        raise profile_module.ConfigurationError(
            "ModelProviderConfigError",
            f"fallback model provider rejected the call for profile "
            f"'{fallback_profile.profileName}' after primary profile "
            f"'{primary_name}' failed ({category})",
        )
    raise profile_module.ConfigurationError(
        "ModelProviderUnavailable",
        f"model provider for profile '{primary_name}' failed ({category}); "
        f"fallback profile '{fallback_profile.profileName}' also failed "
        f"({fallback_category})",
    )
