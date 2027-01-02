"""The agent runtime's M2M client-credentials token provider (task 2.2).

The runtime authenticates to the model-registry API and the AgentCore Gateway
with its own service identity (design › Profile resolution to LiteLLM › M2M
token; threat-model S-3 / I-2). The client secret is read from Secrets
Manager (``GALAXY_M2M_SECRET_NAME`` — the SecretString IS the client secret)
at run time, exchanged at the Cognito token endpoint (``GALAXY_AUTH_TOKEN_ENDPOINT``
+ ``GALAXY_M2M_CLIENT_ID``) with the client-credentials grant, and the access
token is cached in memory for 55 minutes (Cognito access tokens live 60).

**The client secret and the request body are never logged, echoed or
returned**: only the exchanged access token is returned, and every failure
names only the exception type.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

__all__ = [
    "M2M_SECRET_ENV",
    "M2M_SECRET_NAME",
    "TOKEN_TIMEOUT_SECONDS",
    "TOKEN_TTL_SECONDS",
    "M2MTokenError",
    "M2MTokenProvider",
    "get_m2m_token",
    "m2m_token_provider",
    "reset_token_cache",
]

_logger = logging.getLogger(__name__)

#: The runtime M2M client secret (Secrets Manager; the SecretString is the
#: client secret). The stack sets GALAXY_M2M_SECRET_NAME to this value.
M2M_SECRET_NAME = "galaxy/dev/agent-runtime/m2m-client-secret"
M2M_SECRET_ENV = "GALAXY_M2M_SECRET_NAME"

#: Cache the token for 55 minutes (Cognito access tokens live 60).
TOKEN_TTL_SECONDS = 55 * 60

#: Bound the client-credentials exchange.
TOKEN_TIMEOUT_SECONDS = 10.0

#: ``(secret_name) -> SecretString`` (the injected seam / Secrets Manager read).
SecretReader = Callable[[str], str]


class M2MTokenError(RuntimeError):
    """The token exchange or client-secret read failed.

    The message names only the failing exception type — the request carries
    the client secret and is never echoed.
    """


def _read_secret_from_secrets_manager(reference: str) -> str:
    """Production secret reader: ``GetSecretValue`` for the client secret."""
    import boto3

    client = boto3.client("secretsmanager")
    response = client.get_secret_value(SecretId=reference)
    secret = response.get("SecretString")
    if not isinstance(secret, str) or not secret:
        raise RuntimeError("secret response carried no SecretString")
    return secret


class M2MTokenProvider:
    """Client-credentials token provider with a 55-minute in-memory cache."""

    def __init__(
        self,
        *,
        secret_reader: SecretReader | None = None,
        urlopen: Callable[..., Any] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._secret_reader = secret_reader
        self._urlopen: Callable[..., Any] = urlopen or urllib.request.urlopen
        self._monotonic = monotonic
        self._cache: tuple[str, float] | None = None
        self._lock = threading.Lock()

    def reset(self) -> None:
        """Drop the cached token (test teardown)."""
        with self._lock:
            self._cache = None

    def token(self) -> str:
        """Return a cached access token or perform one client-credentials grant."""
        with self._lock:
            cached = self._cache
            if cached is not None and cached[1] > self._monotonic():
                return cached[0]

            client_id = os.environ.get("GALAXY_M2M_CLIENT_ID", "")
            endpoint = os.environ.get("GALAXY_AUTH_TOKEN_ENDPOINT", "")
            secret_name = os.environ.get(M2M_SECRET_ENV) or M2M_SECRET_NAME
            if not client_id or not endpoint:
                raise M2MTokenError(
                    "GALAXY_M2M_CLIENT_ID and GALAXY_AUTH_TOKEN_ENDPOINT are "
                    "required for the runtime M2M token"
                )

            client_secret = self._read_client_secret(secret_name)
            body = urllib.parse.urlencode(
                {
                    "grant_type": "client_credentials",
                    "client_id": client_id,
                    "client_secret": client_secret,
                }
            ).encode("utf-8")
            request = urllib.request.Request(
                endpoint,
                data=body,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            raw = self._exchange(request)
            token = _parse_access_token(raw)
            self._cache = (token, self._monotonic() + TOKEN_TTL_SECONDS)
            _logger.info("obtained runtime M2M access token")
            return token

    def _read_client_secret(self, secret_name: str) -> str:
        reader = self._secret_reader or _read_secret_from_secrets_manager
        failure: str | None = None
        secret = ""
        try:
            secret = reader(secret_name)
        except Exception as exc:  # noqa: BLE001 — name only the exception type
            failure = type(exc).__name__
        if failure is not None:
            raise M2MTokenError(f"M2M client secret read failed: {failure}")
        if not isinstance(secret, str) or not secret:
            raise M2MTokenError("M2M client secret was empty")
        return str(secret)

    def _exchange(self, request: urllib.request.Request) -> str:
        failure: str | None = None
        raw = ""
        try:
            with self._urlopen(request, timeout=TOKEN_TIMEOUT_SECONDS) as response:
                raw = response.read().decode("utf-8")
        except Exception as exc:  # noqa: BLE001 — name only the exception type
            failure = type(exc).__name__
        if failure is not None:
            raise M2MTokenError(f"M2M token exchange failed: {failure}")
        return raw


def _parse_access_token(raw: str) -> str:
    """Extract ``access_token`` from the token response; never echo the body."""
    payload: Any = None
    try:
        payload = json.loads(raw)
    except ValueError:
        payload = None
    token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token:
        raise M2MTokenError("M2M token response carried no access_token")
    return token


#: Process-level default provider (55-minute token cache per warm environment).
_default_provider: M2MTokenProvider | None = None


def get_m2m_token() -> str:
    """Return the runtime's M2M access token through the process default provider."""
    global _default_provider
    if _default_provider is None:
        _default_provider = M2MTokenProvider()
    return _default_provider.token()


def m2m_token_provider() -> Callable[[], str]:
    """Return the token-provider callable (cached client-credentials grant)."""
    return get_m2m_token


def reset_token_cache() -> None:
    """Drop the cached token and the process provider (test teardown)."""
    global _default_provider
    _default_provider = None
