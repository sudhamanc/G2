"""Environment configuration for the party simulator (design §8).

``AuthConfig`` is built from the ``GALAXY_AUTH_*`` variables the
``Galaxy-dev-PartySimulator`` stack sets; the audience is the **PKCE web client
only** (the control API requires an authenticated user holding the ``admin``
role — handler-side check, the CPQ-simulator D7 pattern; no M2M client, the
simulator makes no outbound calls, design D8).

The runtime configuration (scenario, latency, failure rate, seed) lives in the
``CONFIG#current`` item and is changed through the control API — it is **not**
environment configuration.
"""

from __future__ import annotations

import os

from galaxy_common.auth import AuthConfig

__all__ = ["API_BASE_PATH", "auth_config", "state_table_name"]

#: Base path of the deployed party simulator HTTP API (contract › servers).
API_BASE_PATH = "/_sim/party"


def auth_config() -> AuthConfig:
    """Handler-side JWT configuration (inert until the env is set)."""
    issuer = os.environ.get("GALAXY_AUTH_ISSUER", "")
    jwks_url = os.environ.get("GALAXY_AUTH_JWKS_URL")
    if not jwks_url and issuer:
        jwks_url = f"{issuer.rstrip('/')}/.well-known/jwks.json"
    audience_raw = os.environ.get("GALAXY_AUTH_AUDIENCE", "")
    audience = tuple(part.strip() for part in audience_raw.split(",") if part.strip())
    return AuthConfig(issuer=issuer, audience=audience, jwks_url=jwks_url or "")


def state_table_name() -> str:
    """The ``party-simulator-state`` table (stack output)."""
    return os.environ.get("PARTY_STATE_TABLE_NAME", "")
