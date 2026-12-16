"""Environment configuration for the email-capture simulator (the
inventory simulator's pattern)."""

from __future__ import annotations

import os

from galaxy_common.auth import AuthConfig

__all__ = ["auth_config"]


def auth_config() -> AuthConfig:
    """The control API's JWT authentication configuration (the capture API
    is API-key authenticated — TM-1/V-7)."""
    issuer = os.environ.get("GALAXY_AUTH_ISSUER", "")
    jwks_url = os.environ.get("GALAXY_AUTH_JWKS_URL")
    if not jwks_url and issuer:
        jwks_url = f"{issuer.rstrip('/')}/.well-known/jwks.json"
    audience_raw = os.environ.get("GALAXY_AUTH_AUDIENCE", "")
    audience = tuple(part.strip() for part in audience_raw.split(",") if part.strip())
    return AuthConfig(issuer=issuer, audience=audience, jwks_url=jwks_url or "")
