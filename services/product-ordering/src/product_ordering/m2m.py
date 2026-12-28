"""The dedicated M2M token provider for product-ordering (ADR-0003/0004).

The component publishes its events through the hub publish boundary **and**
reads the product catalog with a **dedicated** confidential Cognito client
(``galaxy-dev-product-ordering-m2m`` — one client, two audiences: the hub's
``GALAXY_AUTH_AUDIENCE`` includes it, and the ProductCatalog stack's audience
gains it additively — D4/ADR-0009). The client secret is read from Secrets
Manager (``galaxy/dev/product-ordering/m2m-client-secret`` — the SecretString
IS the client secret) at run time, exchanged at the Cognito token endpoint
(``GALAXY_AUTH_TOKEN_ENDPOINT`` + ``GALAXY_M2M_CLIENT_ID``, stack outputs)
with the client-credentials grant, and cached 55 min per warm environment.

**The secret value is never logged, cached or returned** — only the exchanged
access token is. The error path carries no secret detail (the request body
carries the client secret, so it is never echoed). Both the API and the
consumer function read this secret (TM-PO-01 — each with ``GetSecretValue``
scoped to the secret path).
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

from product_ordering import deps

__all__ = ["M2M_SECRET_NAME", "m2m_token_provider", "reset_token_cache"]

_logger = logging.getLogger(__name__)

#: The dedicated M2M client secret (Secrets Manager; the client is bound to the
#: ``product-ordering`` source component only — ADR-0003 / design D11).
M2M_SECRET_NAME = "galaxy/dev/product-ordering/m2m-client-secret"

#: Cache the token for 55 minutes (Cognito access tokens live 60 min).
_TOKEN_TTL_S = 55 * 60

#: Module-level token cache (per warm environment): (token, monotonic expiry).
_token_cache: tuple[str, float] | None = None
#: Serialises cold-start token exchange when concurrent catalog reads fetch
#: several specification versions (avoids duplicate Secrets Manager/Cognito
#: calls).
_token_lock = threading.Lock()


def reset_token_cache() -> None:
    """Drop the cached token (test teardown)."""
    global _token_cache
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
                "for the product-ordering M2M token"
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
            # carries the client secret); the error names only the exception type.
            raise RuntimeError(
                f"M2M token exchange failed: {type(exc).__name__}"
            ) from None
        token = json.loads(raw).get("access_token")
        if not token:
            raise RuntimeError("M2M token response carried no access_token")
        _token_cache = (str(token), time.monotonic() + _TOKEN_TTL_S)
        _logger.info("obtained M2M access token (secret read from Secrets Manager)")
        return str(token)
