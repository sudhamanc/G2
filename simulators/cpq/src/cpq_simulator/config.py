"""Environment configuration for the CPQ simulator (design › Configuration).

``AuthConfig`` is built from the ``GALAXY_AUTH_*`` variables the
``Galaxy-dev-CpqSimulator`` stack sets; the audience is the **PKCE web client
only** (an M2M token fails the audience check → 401 ``InvalidAudience``, T-2).
The runtime configuration (scenario, seed, latency, failure rate, retry policy,
read timeout, target, channel) lives in the ``CONFIG#current`` item and is
changed through the control API — it is **not** environment configuration.
"""

from __future__ import annotations

import os

from galaxy_common.auth import AuthConfig

__all__ = [
    "API_BASE_PATH",
    "DEFAULT_M2M_SECRET_NAME",
    "auth_config",
    "m2m_client_id",
    "m2m_secret_name",
    "state_table_name",
    "token_endpoint",
]

#: Base path of the deployed CPQ simulator HTTP API (contract › servers).
API_BASE_PATH = "/_sim/cpq"

#: The dedicated M2M client secret (Secrets Manager; provisioned by the
#: ComponentIdentities registry, ADR-0004).
DEFAULT_M2M_SECRET_NAME = "galaxy/dev/cpq-simulator/m2m-client-secret"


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
    """The ``cpq-simulator-state`` table (stack output)."""
    return os.environ.get("CPQ_STATE_TABLE_NAME", "")


def m2m_client_id() -> str:
    """The dedicated target-facing M2M client (ComponentIdentities output)."""
    return os.environ.get("GALAXY_CPQ_M2M_CLIENT_ID", "")


def m2m_secret_name() -> str:
    """The M2M client secret name (Secrets Manager only)."""
    return os.environ.get("GALAXY_CPQ_M2M_SECRET_NAME", DEFAULT_M2M_SECRET_NAME)


def token_endpoint() -> str:
    """The client-credentials token endpoint (Identity stack output)."""
    return os.environ.get("GALAXY_AUTH_TOKEN_ENDPOINT", "")
