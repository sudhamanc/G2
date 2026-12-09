"""The dedicated M2M token provider for service-catalog publishing (ADR-0003/0004).

The component publishes its state-change events through the hub publish boundary
with a **dedicated** confidential Cognito client bound by Cedar to
``context.sourceComponent == "service-catalog"``. The client secret is read from
Secrets Manager (``galaxy/dev/service-catalog/m2m-client-secret`` — the
``SecretString`` IS the client secret) at run time, exchanged at the Cognito token
endpoint (``GALAXY_AUTH_TOKEN_ENDPOINT`` + ``GALAXY_M2M_CLIENT_ID``, stack outputs)
with the client-credentials grant, and the resulting access token is cached per
warm environment for 55 minutes (Cognito tokens live 60).

**The secret is never logged, cached or returned** — only the access token is, and
every failure names only an exception type (the request body carries the secret).
"""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from service_catalog import deps

__all__ = ["M2M_SECRET_NAME", "m2m_token_provider", "reset_token_cache"]

_logger = logging.getLogger(__name__)

M2M_SECRET_NAME = "galaxy/dev/service-catalog/m2m-client-secret"
_TOKEN_TTL_S = 55 * 60
_TIMEOUT_S = 10

#: Seams replaced in tests (clock and HTTP opener).
_monotonic: Callable[[], float] = time.monotonic
_urlopen: Callable[..., Any] = urllib.request.urlopen

#: Per-warm-environment cache: ``(access token, monotonic expiry)``.
_token_cache: tuple[str, float] | None = None


def reset_token_cache() -> None:
    """Drop the cached token (test teardown)."""
    global _token_cache
    _token_cache = None


def m2m_token_provider() -> Callable[[], str]:
    """The token-provider callable handed to :class:`~galaxy_common.events.HubPublisher`."""
    return _get_token


def _get_token() -> str:
    global _token_cache
    cached = _token_cache
    if cached is not None and cached[1] > _monotonic():
        return cached[0]

    client_id = os.environ.get("GALAXY_M2M_CLIENT_ID", "")
    endpoint = os.environ.get("GALAXY_AUTH_TOKEN_ENDPOINT", "")
    if not client_id or not endpoint:
        raise RuntimeError(
            "GALAXY_M2M_CLIENT_ID and GALAXY_AUTH_TOKEN_ENDPOINT are required for the "
            "service-catalog M2M token"
        )
    client_secret = str(
        deps.get_secrets().get_secret_value(SecretId=M2M_SECRET_NAME)["SecretString"]
    )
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
    failure: str | None = None
    raw = ""
    try:
        with _urlopen(request, timeout=_TIMEOUT_S) as response:
            raw = response.read().decode("utf-8")
    except Exception as exc:  # noqa: BLE001 - the request carries the secret: name the type only
        failure = type(exc).__name__
    if failure is not None:
        raise RuntimeError(f"M2M token exchange failed: {failure}")
    try:
        token = json.loads(raw).get("access_token")
    except (ValueError, AttributeError):
        token = None
    if not token:
        raise RuntimeError("M2M token response carried no access_token")
    _token_cache = (str(token), _monotonic() + _TOKEN_TTL_S)
    _logger.info("obtained M2M access token")
    return str(token)
