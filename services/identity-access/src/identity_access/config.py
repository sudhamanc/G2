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

#: Environment variable naming the SSM parameter that holds the
#: project-management API base URL the group-deletion guard reads (design ›
#: Configuration). One value per environment:
#: ``/galaxy/<env>/project-management/api-endpoint``.
PM_API_ENDPOINT_PARAMETER_ENV = "GALAXY_PM_API_ENDPOINT_PARAMETER"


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


def pm_api_endpoint_parameter() -> str:
    """The **name** of the project-management API-endpoint SSM parameter.

    Reads ``GALAXY_PM_API_ENDPOINT_PARAMETER`` (design › Configuration; e.g.
    ``/galaxy/dev/project-management/api-endpoint``). Empty when unset or
    blank, which fails the deletion guard cleanly with a 503
    ``ServiceUnavailable`` ``The policy configuration is unavailable``. The
    project-management stack is the parameter's sole writer; the name is
    stack configuration, never request-derived.
    """
    return os.environ.get(PM_API_ENDPOINT_PARAMETER_ENV, "").strip()
