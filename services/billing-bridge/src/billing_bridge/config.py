"""Configuration for the billing-bridge handlers (design §12 — task 3.2).

``AuthConfig`` is built from the ``GALAXY_AUTH_*`` environment variables the
``Galaxy-dev-BillingBridge`` stack sets (the delivered identity-access
pattern). The API base path is the deployed HTTP API's base path (contract ›
servers): ``/tmf-api/billingBridgeManagement/v5``.

The retry policy (design §3.3) is configured per deployment via the
``GALAXY_BILLING_*`` env vars (ISO 8601 durations like ``PT2S`` or plain
seconds); the defaults satisfy the spec's "configured policy". The consumer
function's env drops **only** the JWT/Cedar/idempotency vars and
``GALAXY_CALLBACK_HMAC_SECRET_ARN`` (TM-IS-04 — the consumer never verifies a
callback) and retains ``GALAXY_M2M_CLIENT_ID``, ``GALAXY_AUTH_TOKEN_ENDPOINT``,
``GALAXY_HUB_PUBLISH_URL``, ``GALAXY_HUB_URL`` and ``GALAXY_PRODUCT_CATALOG_URL``
— the shared accept module dispatches on the queue path too.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from galaxy_common.auth import AuthConfig

__all__ = [
    "API_BASE_PATH",
    "RetryConfig",
    "auth_config",
    "parse_duration_seconds",
    "retry_config",
]

#: Base path of the deployed billing-bridge HTTP API (contract › servers).
API_BASE_PATH = "/tmf-api/billingBridgeManagement/v5"

#: The ISO 8601 duration shape the stack sets (``PT2S``, ``PT5M``, ``PT2M``,
#: ``PT30S``) — hours/minutes/seconds only (the retry policy's budget).
_ISO_DURATION_RE = re.compile(
    r"^P(?:(?P<days>\d+(?:\.\d+)?)D)?"
    r"(?:T(?:(?P<hours>\d+(?:\.\d+)?)H)?"
    r"(?:(?P<minutes>\d+(?:\.\d+)?)M)?"
    r"(?:(?P<seconds>\d+(?:\.\d+)?)S)?)?$"
)


def auth_config() -> AuthConfig:
    """The handler-side JWT authentication configuration (inert at build).

    ``issuer`` = ``GALAXY_AUTH_ISSUER``; ``audience`` = the comma-separated
    ``GALAXY_AUTH_AUDIENCE`` (the PKCE web client id + the submitter system
    client id — design D10); ``jwks_url`` = ``GALAXY_AUTH_JWKS_URL``, derived
    from the issuer when absent (the delivered identity-access pattern).
    """
    issuer = os.environ.get("GALAXY_AUTH_ISSUER", "")
    jwks_url = os.environ.get("GALAXY_AUTH_JWKS_URL")
    if not jwks_url and issuer:
        jwks_url = f"{issuer.rstrip('/')}/.well-known/jwks.json"
    audience_raw = os.environ.get("GALAXY_AUTH_AUDIENCE", "")
    audience = tuple(part.strip() for part in audience_raw.split(",") if part.strip())
    return AuthConfig(issuer=issuer, audience=audience, jwks_url=jwks_url or "")


def parse_duration_seconds(value: str) -> float:
    """Parse an ISO 8601 duration (``PT2S``/``PT5M``/``PT2M``/``PT30S``) or a
    plain number of seconds into seconds."""
    raw = value.strip()
    if not raw:
        raise ValueError("empty duration")
    if raw.upper().startswith("P"):
        match = _ISO_DURATION_RE.match(raw.upper())
        if not match or not any(match.groupdict().values()):
            raise ValueError(f"unsupported ISO 8601 duration: {value!r}")
        parts = match.groupdict()
        return (
            float(parts["days"] or 0) * 86400
            + float(parts["hours"] or 0) * 3600
            + float(parts["minutes"] or 0) * 60
            + float(parts["seconds"] or 0)
        )
    return float(raw)


@dataclass(frozen=True)
class RetryConfig:
    """The retry policy (design §3.3) — configured per deployment; the
    defaults satisfy the spec's "configured policy"."""

    max_attempts: int = 5
    backoff_initial_s: float = 2.0
    backoff_coefficient: float = 2.0
    backoff_max_s: float = 300.0
    confirmation_timeout_s: float = 120.0
    dispatch_grace_s: float = 30.0

    def backoff_for(self, attempts: int) -> float:
        """The unjittered exponential backoff ceiling for the given attempt
        count: ``initial * coefficient ** (attempts - 1)``, capped at
        ``backoff_max_s``. The caller applies the jitter (deterministic tests
        inject it)."""
        return min(
            self.backoff_max_s,
            self.backoff_initial_s * (self.backoff_coefficient ** max(0, attempts - 1)),
        )

    def confirmation_deadline(self, sent_at: datetime) -> datetime:
        """The ``confirm_by`` derivation for a ``sent`` instruction: the
        confirmation deadline (``sent_at`` + confirmation timeout) — the
        sweeper's scan key (design §2/§3.3)."""
        return sent_at + timedelta(seconds=self.confirmation_timeout_s)

    def dispatch_retry_time(self, now: datetime, attempts: int) -> datetime:
        """The ``confirm_by`` derivation for an ``accepted`` instruction: the
        next dispatch retry time (``now`` + backoff(attempts)) — the same
        column, the second documented meaning (design §2/§3.3)."""
        return now + timedelta(seconds=self.backoff_for(attempts))


def _duration_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return parse_duration_seconds(raw)
    except ValueError:
        return default


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    try:
        return int(raw) if raw is not None else default
    except ValueError:
        return default


def retry_config() -> RetryConfig:
    """The retry policy from the ``GALAXY_BILLING_*`` env vars (§12)."""
    return RetryConfig(
        max_attempts=_int_env("GALAXY_BILLING_MAX_ATTEMPTS", 5),
        backoff_initial_s=_duration_env("GALAXY_BILLING_BACKOFF_INITIAL", 2.0),
        backoff_coefficient=_duration_env("GALAXY_BILLING_BACKOFF_COEFFICIENT", 2.0),
        backoff_max_s=_duration_env("GALAXY_BILLING_BACKOFF_MAX", 300.0),
        confirmation_timeout_s=_duration_env(
            "GALAXY_BILLING_CONFIRMATION_TIMEOUT", 120.0
        ),
        dispatch_grace_s=_duration_env("GALAXY_BILLING_DISPATCH_GRACE", 30.0),
    )
