"""Configuration for the service-catalog handlers (design › Configuration).

``AuthConfig`` is built from the ``GALAXY_AUTH_*`` variables the
``Galaxy-dev-ServiceCatalog`` stack sets; the audience is the web client plus the
service-catalog M2M client. Limits are code constants stated by the contract and
design — never runtime-configurable.
"""

from __future__ import annotations

import os

from galaxy_common.auth import AuthConfig

__all__ = [
    "API_BASE_PATH",
    "MAX_BODY_BYTES",
    "MAX_PATTERN_BODY_BYTES",
    "auth_config",
    "product_catalog_url",
]

#: Base path of the deployed service-catalog HTTP API (contract › servers).
API_BASE_PATH = "/tmf-api/serviceCatalogManagement/v5"

#: TM-SC-2: raw body limit for every route except pattern create/patch.
MAX_BODY_BYTES = 64 * 1024
#: Raw body limit for ``fulfillmentPattern`` create/patch (DSL ≤ 256 KB + envelope).
MAX_PATTERN_BODY_BYTES = 256 * 1024 + 4096


def auth_config() -> AuthConfig:
    """Handler-side JWT configuration (inert until the env is set)."""
    issuer = os.environ.get("GALAXY_AUTH_ISSUER", "")
    jwks_url = os.environ.get("GALAXY_AUTH_JWKS_URL")
    if not jwks_url and issuer:
        jwks_url = f"{issuer.rstrip('/')}/.well-known/jwks.json"
    audience_raw = os.environ.get("GALAXY_AUTH_AUDIENCE", "")
    audience = tuple(part.strip() for part in audience_raw.split(",") if part.strip())
    return AuthConfig(issuer=issuer, audience=audience, jwks_url=jwks_url or "")


def product_catalog_url() -> str:
    """The fixed product-catalog API base URL (stack output; never request data)."""
    return os.environ.get("GALAXY_PRODUCT_CATALOG_URL", "")
