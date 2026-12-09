"""Configuration for the product-catalog handlers (design › Configuration).

``AuthConfig`` is built from the ``GALAXY_AUTH_*`` environment variables the
``Galaxy-dev-ProductCatalog`` stack sets (the delivered identity-access
pattern). The API base path is the deployed HTTP API's base path (contract ›
servers): ``/tmf-api/productCatalogManagement/v5``.
"""

from __future__ import annotations

import os

from galaxy_common.auth import AuthConfig

__all__ = ["API_BASE_PATH", "auth_config"]

#: Base path of the deployed product-catalog HTTP API (contract › servers).
API_BASE_PATH = "/tmf-api/productCatalogManagement/v5"


def auth_config() -> AuthConfig:
    """The handler-side JWT authentication configuration (inert at build).

    ``issuer`` = ``GALAXY_AUTH_ISSUER``; ``audience`` = the comma-separated
    ``GALAXY_AUTH_AUDIENCE`` (the PKCE client id + the dedicated M2M client
    id); ``jwks_url`` = ``GALAXY_AUTH_JWKS_URL``, derived from the issuer when
    absent (the delivered identity-access pattern).
    """
    issuer = os.environ.get("GALAXY_AUTH_ISSUER", "")
    jwks_url = os.environ.get("GALAXY_AUTH_JWKS_URL")
    if not jwks_url and issuer:
        jwks_url = f"{issuer.rstrip('/')}/.well-known/jwks.json"
    audience_raw = os.environ.get("GALAXY_AUTH_AUDIENCE", "")
    audience = tuple(part.strip() for part in audience_raw.split(",") if part.strip())
    return AuthConfig(issuer=issuer, audience=audience, jwks_url=jwks_url or "")
