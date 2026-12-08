"""Environment configuration for the party-account handlers (design §11).

``AuthConfig`` is built from the ``GALAXY_AUTH_*`` environment variables the
``Galaxy-dev-PartyAccount`` stack sets (the delivered identity-access pattern).
The API base paths are the deployed HTTP API's base paths (contract › servers):
the three TMF base paths plus the marked Galaxy-extension base path.

The consumer and sync functions' env drops **only** the JWT/Cedar vars
(``GALAXY_AUTH_ISSUER``, ``GALAXY_AUTH_JWKS_URL``, ``GALAXY_AUTH_AUDIENCE``,
``GALAXY_VP_POLICY_STORE_ID``) and **retains ``IDEMPOTENCY_TABLE_NAME``**
(TM-PA-03 — the shared idempotent handlers run the delivered
``IdempotencyGateway`` on the queue path too) plus ``GALAXY_M2M_CLIENT_ID``,
``GALAXY_AUTH_TOKEN_ENDPOINT``, ``GALAXY_HUB_PUBLISH_URL`` and
``PARTY_SYSTEM_BASE_URL``.
"""

from __future__ import annotations

import os

from galaxy_common.auth import AuthConfig

__all__ = [
    "ACCOUNT_BASE_PATH",
    "CUSTOMER_BASE_PATH",
    "EXTENSION_BASE_PATH",
    "PARTY_ROLE_BASE_PATH",
    "auth_config",
    "party_system_base_url",
]

#: Base paths of the deployed party-account HTTP API (contract › servers).
CUSTOMER_BASE_PATH = "/tmf-api/customerManagement/v5"
PARTY_ROLE_BASE_PATH = "/tmf-api/partyManagement/v5"
ACCOUNT_BASE_PATH = "/tmf-api/accountManagement/v5"
EXTENSION_BASE_PATH = "/galaxy/party-account/v1"


def auth_config() -> AuthConfig:
    """The handler-side JWT authentication configuration (inert at build).

    ``issuer`` = ``GALAXY_AUTH_ISSUER``; ``audience`` = the comma-separated
    ``GALAXY_AUTH_AUDIENCE`` (the PKCE web client id + future consumer clients);
    ``jwks_url`` = ``GALAXY_AUTH_JWKS_URL``, derived from the issuer when
    absent (the delivered identity-access pattern).
    """
    issuer = os.environ.get("GALAXY_AUTH_ISSUER", "")
    jwks_url = os.environ.get("GALAXY_AUTH_JWKS_URL")
    if not jwks_url and issuer:
        jwks_url = f"{issuer.rstrip('/')}/.well-known/jwks.json"
    audience_raw = os.environ.get("GALAXY_AUTH_AUDIENCE", "")
    audience = tuple(part.strip() for part in audience_raw.split(",") if part.strip())
    return AuthConfig(issuer=issuer, audience=audience, jwks_url=jwks_url or "")


def party_system_base_url() -> str:
    """The fixed source-of-truth base URL (D10 — never caller-supplied)."""
    return os.environ.get("PARTY_SYSTEM_BASE_URL", "")
