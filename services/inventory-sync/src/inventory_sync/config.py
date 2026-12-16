"""Configuration for the inventory-sync handlers (design §12).

``AuthConfig`` is built from the ``GALAXY_AUTH_*`` environment variables the
``Galaxy-dev-InventorySync`` stack sets (the delivered identity-access
pattern). The API base path is the deployed HTTP API's base path (contract ›
servers): ``/tmf-api/inventorySyncManagement/v5``.

The retry policy (design §3.3) is configured per deployment via the
``GALAXY_INVENTORY_*`` env vars; the defaults satisfy the spec's "configured
policy". The consumer function's env drops **only** the JWT/Cedar/idempotency
vars and ``GALAXY_CALLBACK_HMAC_SECRET_ARN`` (TM-IS-04 — the consumer never
verifies a callback) and retains ``GALAXY_M2M_CLIENT_ID``,
``GALAXY_AUTH_TOKEN_ENDPOINT``, ``GALAXY_HUB_PUBLISH_URL`` and
``GALAXY_HUB_SEAM``/``GALAXY_HUB_URL`` — the shared accept module reads the
M2M secret and dispatches on the queue path too.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from galaxy_common.auth import AuthConfig

__all__ = [
    "API_BASE_PATH",
    "RetryConfig",
    "adoption_chunk",
    "adoption_max_entries",
    "auth_config",
    "retry_config",
]

#: Base path of the deployed inventory-sync HTTP API (contract › servers).
API_BASE_PATH = "/tmf-api/inventorySyncManagement/v5"


def auth_config() -> AuthConfig:
    """The handler-side JWT authentication configuration (inert at build).

    ``issuer`` = ``GALAXY_AUTH_ISSUER``; ``audience`` = the comma-separated
    ``GALAXY_AUTH_AUDIENCE`` (the PKCE web client id + the submitter system
    client ids — design D10); ``jwks_url`` = ``GALAXY_AUTH_JWKS_URL``, derived
    from the issuer when absent (the delivered identity-access pattern).
    """
    issuer = os.environ.get("GALAXY_AUTH_ISSUER", "")
    jwks_url = os.environ.get("GALAXY_AUTH_JWKS_URL")
    if not jwks_url and issuer:
        jwks_url = f"{issuer.rstrip('/')}/.well-known/jwks.json"
    audience_raw = os.environ.get("GALAXY_AUTH_AUDIENCE", "")
    audience = tuple(part.strip() for part in audience_raw.split(",") if part.strip())
    return AuthConfig(issuer=issuer, audience=audience, jwks_url=jwks_url or "")


@dataclass(frozen=True)
class RetryConfig:
    """The retry policy (design §3.3) — configured per deployment; the
    defaults satisfy the spec's "configured policy"."""

    max_attempts: int = 3
    backoff_initial_s: float = 2.0
    backoff_coefficient: float = 2.0
    backoff_max_s: float = 60.0
    confirmation_timeout_s: float = 30.0
    dispatch_grace_s: float = 30.0

    def backoff_for(self, attempts: int) -> float:
        """The jittered exponential backoff for the given attempt count
        (±20% jitter, capped at ``backoff_max_s``)."""
        raw = min(
            self.backoff_max_s,
            self.backoff_initial_s * (self.backoff_coefficient ** max(0, attempts - 1)),
        )
        # Jitter is applied by the caller (deterministic tests inject it);
        # this is the unjittered ceiling.
        return raw


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    try:
        return float(raw) if raw is not None else default
    except ValueError:
        return default


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    try:
        return int(raw) if raw is not None else default
    except ValueError:
        return default


def retry_config() -> RetryConfig:
    """The retry policy from the ``GALAXY_INVENTORY_*`` env vars (§12)."""
    return RetryConfig(
        max_attempts=_int_env("GALAXY_INVENTORY_MAX_ATTEMPTS", 3),
        backoff_initial_s=_float_env("GALAXY_INVENTORY_BACKOFF_INITIAL", 2.0),
        backoff_coefficient=_float_env("GALAXY_INVENTORY_BACKOFF_COEFFICIENT", 2.0),
        backoff_max_s=_float_env("GALAXY_INVENTORY_BACKOFF_MAX", 60.0),
        confirmation_timeout_s=_float_env(
            "GALAXY_INVENTORY_CONFIRMATION_TIMEOUT", 30.0
        ),
        dispatch_grace_s=_float_env("GALAXY_INVENTORY_DISPATCH_GRACE", 30.0),
    )


#: The batch-size ceiling (add-installed-base-read-and-adopt; the contract
#: pins the platform maximum 200 — a deployment may lower it via the env).
ADOPTION_MAX_ENTRIES_ENV = "GALAXY_INVENTORY_ADOPTION_MAX_ENTRIES"
DEFAULT_ADOPTION_MAX_ENTRIES = 200

#: The inline dispatch chunk size (sequential within an invocation; the
#: undispatched entries stay ``pending`` for the sweeper).
ADOPTION_CHUNK_ENV = "GALAXY_INVENTORY_ADOPTION_CHUNK"
DEFAULT_ADOPTION_CHUNK = 10


def adoption_max_entries() -> int:
    """The batch-size ceiling (``GALAXY_INVENTORY_ADOPTION_MAX_ENTRIES``,
    default 200 — the contract pins the platform maximum)."""
    return _int_env(ADOPTION_MAX_ENTRIES_ENV, DEFAULT_ADOPTION_MAX_ENTRIES)


def adoption_chunk() -> int:
    """The inline dispatch chunk size (``GALAXY_INVENTORY_ADOPTION_CHUNK``,
    default 10)."""
    return _int_env(ADOPTION_CHUNK_ENV, DEFAULT_ADOPTION_CHUNK)
