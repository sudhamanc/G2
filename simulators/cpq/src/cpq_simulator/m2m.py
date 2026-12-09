"""The simulator's dedicated M2M token exchange (design §9, D8).

The simulator authenticates to the order-intake target with its **dedicated
M2M client** (``galaxy-dev-cpq-simulator-m2m``, provisioned by the
ComponentIdentities registry): the client secret is read from Secrets Manager
(``galaxy/dev/cpq-simulator/m2m-client-secret`` — the SecretString **is** the
secret) at submission time, exchanged at ``GALAXY_AUTH_TOKEN_ENDPOINT``
(client-credentials grant), and cached 55 minutes per warm environment.

**The secret value and the token are never logged, cached to disk, recorded in
a submission record or returned** (T-6): the error paths name only the
exception type, never the request (which carries the secret).
"""

from __future__ import annotations

import json
import logging
import time
import urllib.parse
import urllib.request
from typing import Any

from cpq_simulator import config, deps

__all__ = ["TokenUnavailableError", "get_token", "reset_token_cache"]

_logger = logging.getLogger(__name__)

#: Cache the token for 55 minutes (Cognito access tokens live 60 min).
_TOKEN_TTL_S = 55 * 60

#: Module-level token cache (per warm environment): (token, monotonic expiry).
#: In memory only — never stored, never returned (design › Security).
_token_cache: tuple[str, float] | None = None


class TokenUnavailableError(RuntimeError):
    """The M2M token exchange — or one of its dependencies — is unavailable.

    A token-endpoint HTTP failure, a response without ``access_token`` or a
    missing M2M env config is a **dependency outage**, which the design's
    Error model maps to ``503 ServiceUnavailable`` (RC-3) — not an internal
    error. The submission path catches it, finalises the record as ``failed``
    (never left ``pending``) and answers the mapped error. A ``RuntimeError``
    subclass so existing callers keep working; the message names only the
    exception type — never the request (which carries the client secret).
    """


def reset_token_cache() -> None:
    """Drop the cached token (test teardown)."""
    global _token_cache
    _token_cache = None


def get_token() -> str:
    """A client-credentials access token for the target (cached 55 min)."""
    global _token_cache
    cached = _token_cache
    if cached is not None and cached[1] > time.monotonic():
        return cached[0]

    client_id = config.m2m_client_id()
    endpoint = config.token_endpoint()
    if not client_id or not endpoint:
        raise TokenUnavailableError(
            "GALAXY_CPQ_M2M_CLIENT_ID and GALAXY_AUTH_TOKEN_ENDPOINT are required "
            "for the CPQ simulator's M2M token"
        )

    # The client secret is read from Secrets Manager at run time (never
    # hard-coded); the error path carries no secret detail (T-6).
    secret_response: dict[str, Any] = deps.get_secrets().get_secret_value(
        SecretId=config.m2m_secret_name()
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
        raise TokenUnavailableError(
            f"M2M token exchange failed: {type(exc).__name__}"
        ) from None
    token = json.loads(raw).get("access_token")
    if not token:
        raise TokenUnavailableError("M2M token response carried no access_token")
    _token_cache = (str(token), time.monotonic() + _TOKEN_TTL_S)
    _logger.info("obtained M2M access token (secret read from Secrets Manager)")
    return str(token)
