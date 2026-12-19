"""Environment configuration for the project-management handlers (design §8).

``AuthConfig`` is built from the ``GALAXY_AUTH_*`` environment variables the
``Galaxy-dev-ProjectManagement`` stack sets (the delivered identity-access
pattern). The API base path is the deployed HTTP API's base path (contract ›
servers): ``/tmf-api/projectManagement/v5``.

The consumer function's env drops **only** the JWT/Cedar/idempotency vars
(``GALAXY_AUTH_ISSUER``, ``GALAXY_AUTH_JWKS_URL``, ``GALAXY_AUTH_AUDIENCE``,
``GALAXY_VP_POLICY_STORE_ID``, ``IDEMPOTENCY_TABLE_NAME``) and **retains**
``GALAXY_DEDUPE_TABLE`` (the event-dedupe table), ``GALAXY_HUB_PUBLISH_URL``,
``PRODUCT_ORDERING_BASE_URL``, ``PARTY_ACCOUNT_BASE_URL``,
``GALAXY_M2M_CLIENT_ID`` and ``GALAXY_AUTH_TOKEN_ENDPOINT``.
"""

from __future__ import annotations

import os

from galaxy_common.auth import AuthConfig

__all__ = [
    "BASE_PATH",
    "auth_config",
    "aws_region",
    "document_policy_parameter_name",
    "documents_bucket_name",
    "party_account_base_url",
    "product_ordering_base_url",
    "report_download_ttl_seconds",
]

#: The base path of the deployed project-management HTTP API (contract ›
#: servers).
BASE_PATH = "/tmf-api/projectManagement/v5"


def auth_config() -> AuthConfig:
    """The handler-side JWT authentication configuration (inert at build).

    ``issuer`` = ``GALAXY_AUTH_ISSUER``; ``audience`` = the comma-separated
    ``GALAXY_AUTH_AUDIENCE`` (the PKCE web client id + the component's M2M
    client); ``jwks_url`` = ``GALAXY_AUTH_JWKS_URL``, derived from the issuer
    when absent (the delivered identity-access pattern).
    """
    issuer = os.environ.get("GALAXY_AUTH_ISSUER", "")
    jwks_url = os.environ.get("GALAXY_AUTH_JWKS_URL")
    if not jwks_url and issuer:
        jwks_url = f"{issuer.rstrip('/')}/.well-known/jwks.json"
    audience_raw = os.environ.get("GALAXY_AUTH_AUDIENCE", "")
    audience = tuple(part.strip() for part in audience_raw.split(",") if part.strip())
    return AuthConfig(issuer=issuer, audience=audience, jwks_url=jwks_url or "")


def product_ordering_base_url() -> str:
    """The fixed product-ordering read base URL (design §6 — never
    caller-supplied; no SSRF surface). Includes the product-ordering API base
    path (``/tmf-api/productOrderingManagement/v5``); the order client appends
    ``/productOrder/{id}`` (the service-ordering convention)."""
    return os.environ.get("PRODUCT_ORDERING_BASE_URL", "")


def party_account_base_url() -> str:
    """The fixed party-account resolution base URL (design §6/§8 — never
    caller-supplied; no SSRF surface). The party-account API endpoint (the
    PartyAccount stack ``ApiEndpoint`` output); the resolution client appends
    ``/galaxy/party-account/v1/reference/customer/{externalId}``
    (``resolveReferenceByExternalId``, §3 step 2)."""
    return os.environ.get("PARTY_ACCOUNT_BASE_URL", "")


def aws_region() -> str:
    """The deployment region (the event-hub ``aws_region()`` pattern). Used by
    the S3 seam so the presigned download URL carries a regional host matching
    the credential scope (PM-DEFECT-3: the global S3 host rejects a non-us-east-1
    scope with 400 ``AuthorizationQueryParametersError``)."""
    return (
        os.environ.get("GALAXY_AWS_REGION")
        or os.environ.get("AWS_REGION")
        or "us-east-2"
    )


def documents_bucket_name() -> str:
    """The shared documents bucket for the report export (design §8 — the
    stack's documents-bucket output; the router role's grant is scoped to
    its ``project-reports/*`` prefix)."""
    return os.environ.get("DOCUMENTS_BUCKET_NAME", "")


def document_policy_parameter_name() -> str:
    """The SSM Parameter Store name of the deploy-free upload policy (design
    › Configuration / D4 — ``/galaxy/<env>/project-management/document-policy``).

    The stack seeds the parameter and may override the name through
    ``DOCUMENT_POLICY_PARAMETER``; the default follows the delivered
    ``galaxy/dev/...`` environment convention (the M2M secret's prefix)."""
    return os.environ.get(
        "DOCUMENT_POLICY_PARAMETER",
        "/galaxy/dev/project-management/document-policy",
    )


def report_download_ttl_seconds() -> int:
    """The presigned download URL TTL (design §8 — default 900 s = 15 min;
    R5: short-lived, single-object)."""
    raw = os.environ.get("REPORT_DOWNLOAD_TTL_SECONDS", "900")
    try:
        return int(raw)
    except ValueError:
        return 900
