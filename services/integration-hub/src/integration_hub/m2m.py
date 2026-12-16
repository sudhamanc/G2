"""The dedicated M2M token provider for integration-hub (ADR-0003/0004;
add-appointment-flowback D3 — the hub becomes an event producer).

Verbatim-shaped copy of the delivered ``project_management.m2m`` pattern: a
**dedicated** confidential Cognito client (provisioned by the
``Galaxy-dev-ComponentIdentities`` registry, bound to the ``integration-hub``
source component only — the Cedar ``publishEvent`` permit pins
``context.sourceComponent == "integration-hub"``, so the hub can publish
**only** as its own source). The client secret is read from Secrets Manager
(``GALAXY_M2M_SECRET_NAME``, default
``galaxy/dev/integration-hub/m2m-client-secret`` — the SecretString IS the
client secret) at run time, exchanged at the Cognito token endpoint
(``GALAXY_AUTH_TOKEN_ENDPOINT`` + ``GALAXY_M2M_CLIENT_ID``, stack outputs)
with the client-credentials grant, and cached 55 min per warm environment.

**The secret value is never logged, cached or returned** — only the exchanged
access token is. The error path carries no secret detail (the request body
carries the client secret, so it is never echoed).
"""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.parse
import urllib.request
from collections.abc import Callable

from integration_hub import deps

__all__ = [
    "DEFAULT_M2M_SECRET_NAME",
    "m2m_secret_name",
    "m2m_token_provider",
    "reset_token_cache",
]

_logger = logging.getLogger(__name__)

#: The default dedicated M2M client secret (Secrets Manager; the client is
#: bound to the ``integration-hub`` source component only — ADR-0003).
DEFAULT_M2M_SECRET_NAME = "galaxy/dev/integration-hub/m2m-client-secret"

#: Cache the token for 55 minutes (Cognito access tokens live 60 min).
_TOKEN_TTL_S = 55 * 60

#: Module-level token cache (per warm environment): (token, monotonic expiry).
_token_cache: tuple[str, float] | None = None


def reset_token_cache() -> None:
    """Drop the cached token (test teardown)."""
    global _token_cache
    _token_cache = None


def m2m_secret_name() -> str:
    """The publisher secret name (``GALAXY_M2M_SECRET_NAME``, the delivered
    default otherwise)."""
    return os.environ.get("GALAXY_M2M_SECRET_NAME") or DEFAULT_M2M_SECRET_NAME


def m2m_token_provider() -> Callable[[], str]:
    """Return the token-provider callable (cached client-credentials grant)."""
    return _get_token


def _get_token() -> str:
    global _token_cache
    cached = _token_cache
    if cached is not None and cached[1] > time.monotonic():
        return cached[0]

    client_id = os.environ.get("GALAXY_M2M_CLIENT_ID", "")
    endpoint = os.environ.get("GALAXY_AUTH_TOKEN_ENDPOINT", "")
    if not client_id or not endpoint:
        raise RuntimeError(
            "GALAXY_M2M_CLIENT_ID and GALAXY_AUTH_TOKEN_ENDPOINT are required "
            "for the integration-hub M2M token"
        )

    # The client secret is read from Secrets Manager at run time (never
    # hard-coded); the error path carries no secret detail.
    secret_response = deps.get_secrets_client().get_secret_value(
        SecretId=m2m_secret_name()
    )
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
        # carries the client secret); the error names only the exception type.
        raise RuntimeError(f"M2M token exchange failed: {type(exc).__name__}") from None
    token = json.loads(raw).get("access_token")
    if not token:
        raise RuntimeError("M2M token response carried no access_token")
    _token_cache = (str(token), time.monotonic() + _TOKEN_TTL_S)
    _logger.info("obtained M2M access token (secret read from Secrets Manager)")
    return str(token)
