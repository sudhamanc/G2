"""The simulator's callback signing and send (design §9.3, TM-IS-01/TM-IS-03
— task 7.2).

In callback mode (charge start) and under ``late-confirmation``, after
``callbackDelayMs`` the simulator POSTs the confirmation to ``callbackUrl``
(the hub's callback receiver), signing with ``X-Galaxy-Signature`` =
HMAC-SHA256 over ``"<timestamp>.<body>"`` with the **registry entry's**
callback secret in the hub-managed namespace
``galaxy/dev/integration-hub/registry/nrm-simulator/callback-hmac`` (Secrets
Manager, scoped read for the simulator's role) — exactly like a real system
would (the integration-hub skill).

**The simulator's role reads only this secret and its own API key — never the
receiver secret** ``galaxy/dev/billing-bridge/callback-hmac`` that
authenticates confirmations to billing-bridge's callback route (TM-IS-01
split). The hub owns the registry namespace and verifies this leg; the hub
then delivers the completion to billing-bridge's ``callback_url`` signed with
the **receiver** secret.

**The ``callbackUrl`` guard (TM-IS-03):** the CPQ ``url_guard`` pattern is
re-run at **every callback-send** (config-write validates too): https-only,
private/link-local/metadata ranges rejected, resolution failure fails closed
(the send aborts and is logged). Redirects are not followed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from nrm_simulator import deps
from nrm_simulator.url_guard import validate_callback_url

__all__ = [
    "CALLBACK_HMAC_SECRET_NAME",
    "send_signed_callback",
    "sign_callback",
]

_logger = logging.getLogger(__name__)

#: The **registry entry's** callback secret (Secrets Manager, hub-managed
#: namespace). The simulator's role reads only this secret and its API key —
#: never the receiver secret (TM-IS-01 split).
CALLBACK_HMAC_SECRET_NAME = (
    "galaxy/dev/integration-hub/registry/nrm-simulator/callback-hmac"
)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """TM-IS-03: never follow a redirect — a 3xx surfaces as an HTTPError."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


def _registry_callback_secret() -> str:
    """The registry entry's callback secret, read from Secrets Manager at run
    time (never logged, cached or returned)."""
    secret_id = os.environ.get(
        "SIM_CALLBACK_HMAC_SECRET_ARN", CALLBACK_HMAC_SECRET_NAME
    )
    response = deps.get_secrets().get_secret_value(SecretId=secret_id)
    return str(response["SecretString"])


def sign_callback(
    *, body: str, secret: str, timestamp: str | None = None
) -> tuple[str, str]:
    """The ``(timestamp, signature)`` pair: HMAC-SHA256 over
    ``"<timestamp>.<body>"`` (the platform's callback-signing convention).

    The timestamp is **Unix epoch seconds** (a decimal-integer string) — the
    hub's callback receiver (contracts › integration-hub, ``receiveCallback``)
    parses ``X-Galaxy-Timestamp`` as an integer epoch and applies its 5-minute
    replay window; an ISO 8601 value fails ``int()`` and is rejected 401
    ``InvalidSignature`` (deploy-2, board m-1063)."""
    ts = timestamp or str(int(time.time()))
    signature = hmac.new(
        secret.encode("utf-8"), f"{ts}.{body}".encode(), hashlib.sha256
    ).hexdigest()
    return ts, signature


def send_signed_callback(
    *,
    callback_url: str,
    payload: dict[str, Any],
    secret_provider: Callable[[], str] | None = None,
    opener: Any | None = None,
    url_validator: Callable[[str], None] | None = None,
) -> bool:
    """POST the signed confirmation to ``callbackUrl``; return whether it was
    delivered.

    The url_guard re-runs at send time (TM-IS-03 — DNS can change between the
    config write and the send): a guard failure **aborts the send and is
    logged** (fail closed). Redirects are not followed. The secret is read at
    run time and never logged.
    """
    # TM-IS-03: re-check at every send — fail closed.
    validator = url_validator or validate_callback_url
    try:
        validator(callback_url)
    except Exception as exc:  # noqa: BLE001 — the guard fails closed
        _logger.warning(
            "callback aborted: callbackUrl failed the send-time guard",
            extra={"error_type": type(exc).__name__},
        )
        return False

    body = json.dumps(payload)
    secret = (secret_provider or _registry_callback_secret)()
    timestamp, signature = sign_callback(body=body, secret=secret)
    request = urllib.request.Request(
        callback_url,
        data=body.encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Galaxy-Signature": signature,
            "X-Galaxy-Timestamp": timestamp,
        },
        method="POST",
    )
    active_opener = opener or urllib.request.build_opener(_NoRedirect)
    try:
        with active_opener.open(request, timeout=10) as response:
            status = int(response.status)
    except urllib.error.HTTPError as exc:
        _logger.warning(
            "callback delivery rejected by the receiver",
            extra={"status": int(exc.code)},
        )
        return False
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        _logger.warning(
            "callback delivery failed",
            extra={"error_type": type(exc).__name__},
        )
        return False
    if 200 <= status < 300:
        return True
    _logger.warning(
        "callback delivery answered non-success",
        extra={"status": status},
    )
    return False
