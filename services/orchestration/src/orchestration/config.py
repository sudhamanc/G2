"""Configuration for the orchestration handlers (design › Configuration).

``AuthConfig`` is built from the ``GALAXY_AUTH_*`` environment variables the
``Galaxy-dev-Orchestration`` stack sets (the delivered identity-access
pattern). The API base path is the deployed HTTP API's base path (contract ›
servers): ``/tmf-api/processFlowManagement/v4`` (TMF701 v4 — the published
version).

The coordinator and the durable plan-item function read only the DSQL /
dedupe / function-ARN variables — the JWT/Cedar/idempotency vars are the
router's (the delivered service-ordering split).
"""

from __future__ import annotations

import os

from galaxy_common.auth import AuthConfig

__all__ = ["API_BASE_PATH", "auth_config"]

#: Base path of the deployed orchestration HTTP API (contract › servers).
API_BASE_PATH = "/tmf-api/processFlowManagement/v4"


def auth_config() -> AuthConfig:
    """The handler-side JWT authentication configuration (inert at build).

    ``issuer`` = ``GALAXY_AUTH_ISSUER``; ``audience`` = the comma-separated
    ``GALAXY_AUTH_AUDIENCE`` (the PKCE web client id — the orchestration M2M
    client never calls this API, design › D14); ``jwks_url`` =
    ``GALAXY_AUTH_JWKS_URL``, derived from the issuer when absent (the
    delivered identity-access pattern).
    """
    issuer = os.environ.get("GALAXY_AUTH_ISSUER", "")
    jwks_url = os.environ.get("GALAXY_AUTH_JWKS_URL")
    if not jwks_url and issuer:
        jwks_url = f"{issuer.rstrip('/')}/.well-known/jwks.json"
    audience_raw = os.environ.get("GALAXY_AUTH_AUDIENCE", "")
    audience = tuple(part.strip() for part in audience_raw.split(",") if part.strip())
    return AuthConfig(issuer=issuer, audience=audience, jwks_url=jwks_url or "")
