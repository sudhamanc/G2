"""Configuration for the product-ordering handlers (design §10).

``AuthConfig`` is built from the ``GALAXY_AUTH_*`` environment variables the
``Galaxy-dev-ProductOrdering`` stack sets (the delivered identity-access
pattern). The API base path is the deployed HTTP API's base path (contract ›
servers): ``/tmf-api/productOrderingManagement/v5``.

The consumer function's env drops **only** the JWT/Cedar/idempotency vars
(TM-PO-01) and retains ``GALAXY_M2M_CLIENT_ID``, ``GALAXY_AUTH_TOKEN_ENDPOINT``,
``GALAXY_HUB_PUBLISH_URL`` and ``GALAXY_CATALOG_API_URL`` — the shared accept
module reads the M2M secret for catalog validation and post-commit hub publish
on the queue path too.

The agreement path (add-intake-routing-and-agreement) adds two stack-config
env vars: ``GALAXY_HUB_URL`` (the IntegrationHub API base — the ``/invoke``
seam; the billing-bridge precedent) and ``GALAXY_AGREEMENT_SYSTEM_ID`` (the
agreement-system registry entry id). Both are fixed stack config — **no
caller-supplied URL is ever fetched** (threat-model T-4).

The project-hierarchy model adds ``PROJECT_MANAGEMENT_BASE_URL_PARAM`` — the
**name** of the project-management API-endpoint SSM parameter
(``/galaxy/<env>/project-management/api-endpoint``; design › Configuration;
ADR-0045 revision, board m-4084). It is stack config on both the API and the
async consumer function — never request- or event-derived (no SSRF surface);
the ``ProjectClient`` resolves the parameter value at invocation through the
platform's Parameters mechanism.
"""

from __future__ import annotations

import os

from galaxy_common.auth import AuthConfig

__all__ = [
    "API_BASE_PATH",
    "agreement_system_id",
    "auth_config",
    "hub_url",
    "inventory_read_timeout_s",
    "inventory_sync_api_url",
    "project_management_base_url_param",
]

#: Base path of the deployed product-ordering HTTP API (contract › servers).
API_BASE_PATH = "/tmf-api/productOrderingManagement/v5"


def auth_config() -> AuthConfig:
    """The handler-side JWT authentication configuration (inert at build).

    ``issuer`` = ``GALAXY_AUTH_ISSUER``; ``audience`` = the comma-separated
    ``GALAXY_AUTH_AUDIENCE`` (the PKCE web client id + the CPQ simulator's M2M
    client id — design D12); ``jwks_url`` = ``GALAXY_AUTH_JWKS_URL``, derived
    from the issuer when absent (the delivered identity-access pattern).
    """
    issuer = os.environ.get("GALAXY_AUTH_ISSUER", "")
    jwks_url = os.environ.get("GALAXY_AUTH_JWKS_URL")
    if not jwks_url and issuer:
        jwks_url = f"{issuer.rstrip('/')}/.well-known/jwks.json"
    audience_raw = os.environ.get("GALAXY_AUTH_AUDIENCE", "")
    audience = tuple(part.strip() for part in audience_raw.split(",") if part.strip())
    return AuthConfig(issuer=issuer, audience=audience, jwks_url=jwks_url or "")


def hub_url() -> str:
    """The IntegrationHub API base (``GALAXY_HUB_URL`` — the ``/invoke`` seam;
    empty when unset, which fails the agreement path cleanly with a 503)."""
    return os.environ.get("GALAXY_HUB_URL", "")


def agreement_system_id() -> str:
    """The agreement-system registry entry id (``GALAXY_AGREEMENT_SYSTEM_ID``;
    empty when unset — the agreement path fails cleanly with a 503)."""
    return os.environ.get("GALAXY_AGREEMENT_SYSTEM_ID", "")


def inventory_sync_api_url() -> str:
    """The inventory-sync HTTP API base URL (``GALAXY_INVENTORY_SYNC_API_URL``
    — the installed-base read for the lifecycle-intake validation; empty when
    unset, which fails the validation cleanly with a 503 — the
    ``GALAXY_HUB_URL`` precedent)."""
    return os.environ.get("GALAXY_INVENTORY_SYNC_API_URL", "")


def project_management_base_url_param() -> str:
    """The **name** of the project-management API-endpoint SSM parameter
    (``PROJECT_MANAGEMENT_BASE_URL_PARAM`` — the parameter
    ``/galaxy/<env>/project-management/api-endpoint``; design › Configuration;
    ADR-0045 revision). The ``ProjectClient`` resolves its value at invocation
    through the platform's Parameters mechanism; the project-management stack
    is the sole writer, from its own endpoint output — never request- or
    event-derived (no SSRF surface). Empty when unset, which fails intake
    cleanly with a 503 ``ProjectManagementUnavailable``."""
    return os.environ.get("PROJECT_MANAGEMENT_BASE_URL_PARAM", "")


def inventory_read_timeout_s() -> float:
    """The installed-base read client's timeout (``GALAXY_INVENTORY_READ_
    TIMEOUT_S``, default 10 s — sits below the 30 s API function budget)."""
    raw = os.environ.get("GALAXY_INVENTORY_READ_TIMEOUT_S", "")
    if not raw:
        return 10.0
    try:
        return float(raw)
    except ValueError:
        return 10.0
