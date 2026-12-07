"""Configuration for the service-ordering handlers (design §10).

``AuthConfig`` is built from the ``GALAXY_AUTH_*`` environment variables the
``Galaxy-dev-ServiceOrdering`` stack sets (the delivered identity-access
pattern). The API base path is the deployed HTTP API's base path (contract ›
servers): ``/tmf-api/serviceOrderingManagement/v5``.

The consumer function's env drops **only** the JWT/Cedar/idempotency vars and
retains ``GALAXY_M2M_CLIENT_ID``, ``GALAXY_AUTH_TOKEN_ENDPOINT``,
``GALAXY_HUB_PUBLISH_URL``, ``GALAXY_PRODUCT_ORDERING_API_URL`` and
``GALAXY_SERVICE_CATALOG_API_URL`` — the shared decomposition module reads the
M2M secret for order/catalog reads and post-commit hub publish on the queue
path too (design §8; the TM-PO-01 lesson applied up front).
"""

from __future__ import annotations

import os

from galaxy_common.auth import AuthConfig

__all__ = ["API_BASE_PATH", "auth_config"]

#: Base path of the deployed service-ordering HTTP API (contract › servers).
API_BASE_PATH = "/tmf-api/serviceOrderingManagement/v5"


def auth_config() -> AuthConfig:
    """The handler-side JWT authentication configuration (inert at build).

    ``issuer`` = ``GALAXY_AUTH_ISSUER``; ``audience`` = the comma-separated
    ``GALAXY_AUTH_AUDIENCE`` (the PKCE web client id + the service-ordering
    M2M client id — design D13); ``jwks_url`` = ``GALAXY_AUTH_JWKS_URL``,
    derived from the issuer when absent (the delivered identity-access
    pattern).
    """
    issuer = os.environ.get("GALAXY_AUTH_ISSUER", "")
    jwks_url = os.environ.get("GALAXY_AUTH_JWKS_URL")
    if not jwks_url and issuer:
        jwks_url = f"{issuer.rstrip('/')}/.well-known/jwks.json"
    audience_raw = os.environ.get("GALAXY_AUTH_AUDIENCE", "")
    audience = tuple(part.strip() for part in audience_raw.split(",") if part.strip())
    return AuthConfig(issuer=issuer, audience=audience, jwks_url=jwks_url or "")
