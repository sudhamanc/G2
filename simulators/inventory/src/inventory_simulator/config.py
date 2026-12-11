"""Configuration for the inventory simulator (design §9).

``AuthConfig`` is built from the ``GALAXY_AUTH_*`` environment variables the
``Galaxy-dev-InventorySimulator`` stack sets (the control API's admin check —
the delivered identity-access pattern). The run state lives in the
simulator-owned DynamoDB table (``SIM_STATE_TABLE_NAME``); the API key and
the **registry entry's** callback secret (hub-managed namespace — never the
receiver secret; TM-IS-01 split) are read from Secrets Manager at run time.
"""

from __future__ import annotations

import os

from galaxy_common.auth import AuthConfig

__all__ = ["auth_config"]


def auth_config() -> AuthConfig:
    """The control API's handler-side JWT authentication configuration
    (inert at build). ``issuer`` = ``GALAXY_AUTH_ISSUER``; ``audience`` = the
    comma-separated ``GALAXY_AUTH_AUDIENCE``; ``jwks_url`` =
    ``GALAXY_AUTH_JWKS_URL``, derived from the issuer when absent."""
    issuer = os.environ.get("GALAXY_AUTH_ISSUER", "")
    jwks_url = os.environ.get("GALAXY_AUTH_JWKS_URL")
    if not jwks_url and issuer:
        jwks_url = f"{issuer.rstrip('/')}/.well-known/jwks.json"
    audience_raw = os.environ.get("GALAXY_AUTH_AUDIENCE", "")
    audience = tuple(part.strip() for part in audience_raw.split(",") if part.strip())
    return AuthConfig(issuer=issuer, audience=audience, jwks_url=jwks_url or "")
