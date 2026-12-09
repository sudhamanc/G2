"""Configuration for the identity-access handlers (design › Configuration).

``AuthConfig`` is built from the ``GALAXY_AUTH_*`` environment variables the
``Galaxy-dev-Identity`` stack sets; the Cognito user-pool id is derived from
the issuer URL (its last path segment) with an optional explicit override.
"""

from __future__ import annotations

import os

from galaxy_common.auth import AuthConfig

#: Base path of the deployed identity-access HTTP API (contract › servers).
API_BASE_PATH = "/tmf-api/identityAccessManagement/v1"


def auth_config() -> AuthConfig:
    """The handler-side JWT authentication configuration (inert at build)."""
    issuer = os.environ.get("GALAXY_AUTH_ISSUER", "")
    jwks_url = os.environ.get("GALAXY_AUTH_JWKS_URL")
    if not jwks_url and issuer:
        jwks_url = f"{issuer.rstrip('/')}/.well-known/jwks.json"
    audience_raw = os.environ.get("GALAXY_AUTH_AUDIENCE", "")
    audience = tuple(part.strip() for part in audience_raw.split(",") if part.strip())
    return AuthConfig(issuer=issuer, audience=audience, jwks_url=jwks_url or "")


def user_pool_id() -> str:
    """The Cognito user-pool id: explicit override, else the issuer's last segment."""
    override = os.environ.get("GALAXY_COGNITO_USER_POOL_ID")
    if override:
        return override
    issuer = os.environ.get("GALAXY_AUTH_ISSUER", "")
    return issuer.rstrip("/").rsplit("/", 1)[-1] if issuer else ""
