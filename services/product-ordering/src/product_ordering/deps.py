"""Injectable dependency seams (design §5 — thin parse → domain → map).

Every external edge the handlers touch — DSQL, Verified Permissions, Secrets
Manager (the M2M client secret), the hub publisher, the catalog client — is
reached through a module-level seam that unit tests replace with a fake, so the
whole component tests with no AWS. In production the seams are ``None`` and the
real clients are built lazily on first use (``None`` for the DSQL provider
makes :func:`galaxy_common.db.transaction` fall back to the ``GALAXY_DSQL_*``
environment configuration).
"""

from __future__ import annotations

import os
from typing import Any

from galaxy_common.db import ConnectionProvider
from galaxy_common.events import HubPublisher, Publisher
from galaxy_common.policy import PolicyClient

__all__ = [
    "get_agreement_client",
    "get_catalog_client",
    "get_installed_base_client",
    "get_project_management_client",
    "get_provider",
    "get_publisher",
    "get_secrets",
    "get_vp_client",
    "reset",
    "set_agreement_client",
    "set_catalog_client",
    "set_installed_base_client",
    "set_project_management_client",
    "set_provider",
    "set_publisher",
    "set_secrets",
    "set_vp_client",
]

_provider: ConnectionProvider | None = None
_vp_client: PolicyClient | None = None
_secrets_client: Any | None = None
_publisher: Publisher | None = None
_catalog_client: Any | None = None
_agreement_client: Any | None = None
_installed_base_client: Any | None = None
_project_management_client: Any | None = None


def get_provider() -> ConnectionProvider | None:
    """The DSQL connection provider (None → the ``GALAXY_DSQL_*`` default)."""
    return _provider


def set_provider(provider: ConnectionProvider | None) -> None:
    global _provider
    _provider = provider


def get_vp_client() -> PolicyClient | None:
    """The policy decision client (None → the lazy boto3 VP client)."""
    return _vp_client


def set_vp_client(client: PolicyClient | None) -> None:
    global _vp_client
    _vp_client = client


def get_secrets() -> Any:
    """The Secrets Manager client (lazy boto3 in production; the M2M token)."""
    global _secrets_client
    if _secrets_client is None:
        import boto3

        _secrets_client = boto3.client("secretsmanager", region_name="us-east-2")
    return _secrets_client


def set_secrets(client: Any | None) -> None:
    global _secrets_client
    _secrets_client = client


def get_publisher() -> Publisher:
    """The hub publisher (lazy :class:`HubPublisher` with the M2M token in
    production; tests inject a fake)."""
    global _publisher
    if _publisher is None:
        from product_ordering import m2m

        _publisher = HubPublisher(
            token_provider=m2m.m2m_token_provider(),
            url=_hub_publish_url(),
        )
    return _publisher


def _hub_publish_url() -> str:
    return os.environ.get("GALAXY_HUB_PUBLISH_URL", "")


def set_publisher(publisher: Publisher | None) -> None:
    global _publisher
    _publisher = publisher


def get_catalog_client() -> Any:
    """The product-catalog read client (lazy in production; tests inject a
    fake — design §4)."""
    global _catalog_client
    if _catalog_client is None:
        from product_ordering import catalog_client

        _catalog_client = catalog_client.CatalogClient(
            base_url=os.environ.get("GALAXY_CATALOG_API_URL", ""),
            token_provider=None,  # resolved lazily via m2m at first use
        )
    return _catalog_client


def set_catalog_client(client: Any | None) -> None:
    global _catalog_client
    _catalog_client = client


def get_agreement_client() -> Any:
    """The agreement read client (lazy in production: the hub ``/invoke`` seam
    with the M2M bearer; tests inject a fake — design D5)."""
    global _agreement_client
    if _agreement_client is None:
        from product_ordering import agreement, m2m
        from product_ordering.config import agreement_system_id, hub_url

        _agreement_client = agreement.AgreementClient(
            base_url=hub_url(),
            system_id=agreement_system_id(),
            token_provider=m2m.m2m_token_provider(),
        )
    return _agreement_client


def set_agreement_client(client: Any | None) -> None:
    global _agreement_client
    _agreement_client = client


def get_installed_base_client() -> Any:
    """The installed-base read client (lazy in production: inventory-sync's
    read API with the M2M bearer; tests inject a fake — design D4)."""
    global _installed_base_client
    if _installed_base_client is None:
        from product_ordering import installed_base, m2m
        from product_ordering.config import (
            inventory_read_timeout_s,
            inventory_sync_api_url,
        )

        _installed_base_client = installed_base.InstalledBaseClient(
            base_url=inventory_sync_api_url(),
            token_provider=m2m.m2m_token_provider(),
            timeout_s=inventory_read_timeout_s(),
        )
    return _installed_base_client


def set_installed_base_client(client: Any | None) -> None:
    global _installed_base_client
    _installed_base_client = client


def get_project_management_client() -> Any:
    """The project-management release-view read client (lazy in production:
    the bounded release-view read with the M2M bearer; tests inject a fake —
    design › Integration, ADR-0035)."""
    global _project_management_client
    if _project_management_client is None:
        from product_ordering import project_client

        _project_management_client = project_client.ProjectClient()
    return _project_management_client


def set_project_management_client(client: Any | None) -> None:
    global _project_management_client
    _project_management_client = client


def reset() -> None:
    """Restore the production seams (test teardown)."""
    global _provider, _vp_client, _secrets_client, _publisher, _catalog_client
    global _agreement_client, _installed_base_client, _project_management_client
    _provider = None
    _vp_client = None
    _secrets_client = None
    _publisher = None
    _catalog_client = None
    _agreement_client = None
    _installed_base_client = None
    _project_management_client = None
