"""The dedicated M2M token provider for project-management (ADR-0003/0004).

The component publishes its project events through the hub publish boundary
with a **dedicated** confidential Cognito client (provisioned by the
``Galaxy-dev-ComponentIdentities`` registry, bound to the
``project-management`` source component only — T8). The client secret is read
from Secrets Manager (``galaxy/dev/project-management/m2m-client-secret`` —
the SecretString IS the client secret) at run time, exchanged at the Cognito
token endpoint (``GALAXY_AUTH_TOKEN_ENDPOINT`` + ``GALAXY_M2M_CLIENT_ID``,
stack outputs) with the client-credentials grant, and cached 55 min per warm
environment.

**The secret value is never logged, cached or returned** — only the exchanged
access token is. The error path carries no secret detail (the request body
carries the client secret, so it is never echoed). The API **and** consumer
functions read this secret (each with ``GetSecretValue`` scoped to the secret
path — design §7).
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

from project_management import deps

__all__ = ["M2M_SECRET_NAME", "m2m_token_provider", "reset_token_cache"]

_logger = logging.getLogger(__name__)

#: The dedicated M2M client secret (Secrets Manager; the client is bound to the
#: ``project-management`` source component only — ADR-0003 / design §5).
M2M_SECRET_NAME = "galaxy/dev/project-management/m2m-client-secret"

#: Cache the token for 55 minutes (Cognito access tokens live 60 min).
_TOKEN_TTL_S = 55 * 60

#: Module-level token cache (per warm environment): (token, monotonic expiry).
_token_cache: tuple[str, float] | None = None
#: Serializes token refreshes across concurrent reads (one exchange per cold start).
_token_lock = threading.Lock()


def reset_token_cache() -> None:
    """Drop the cached token (test teardown)."""
    global _token_cache
    with _token_lock:
        _token_cache = None


def m2m_token_provider() -> Callable[[], str]:
    """Return the token-provider callable (cached client-credentials grant)."""
    return _get_token


def _get_token() -> str:
    global _token_cache
    cached = _token_cache
    if cached is not None and cached[1] > time.monotonic():
        return cached[0]

    with _token_lock:
        cached = _token_cache
        if cached is not None and cached[1] > time.monotonic():
            return cached[0]

        client_id = os.environ.get("GALAXY_M2M_CLIENT_ID", "")
        endpoint = os.environ.get("GALAXY_AUTH_TOKEN_ENDPOINT", "")
        if not client_id or not endpoint:
            raise RuntimeError(
                "GALAXY_M2M_CLIENT_ID and GALAXY_AUTH_TOKEN_ENDPOINT are required "
                "for the project-management M2M token"
            )

        # The client secret is read from Secrets Manager at run time (never
        # hard-coded); the error path carries no secret detail.
        secret_response = deps.get_secrets().get_secret_value(SecretId=M2M_SECRET_NAME)
        client_secret = str(secret_response["SecretString"])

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
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                raw = response.read().decode("utf-8")
        except Exception as exc:  # noqa: BLE001 — never echo the request (it
            # carries the client secret); the error names only the exception
            # type.
            raise RuntimeError(
                f"M2M token exchange failed: {type(exc).__name__}"
            ) from None
        token = json.loads(raw).get("access_token")
        if not token:
            raise RuntimeError("M2M token response carried no access_token")
        _token_cache = (str(token), time.monotonic() + _TOKEN_TTL_S)
        _logger.info("obtained M2M access token (secret read from Secrets Manager)")
        return str(token)
