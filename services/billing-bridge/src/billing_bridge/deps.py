"""Injectable dependency seams (design §5 — thin parse → domain → map).

Every external edge the handlers touch — DSQL, Verified Permissions, Secrets
Manager (the M2M client secret and the receiver callback HMAC secret), the hub
publisher, the integration-hub seam, the registry resolver and the product
catalog — is reached through a module-level seam that unit tests replace with
a fake, so the whole component tests with no AWS. In production the seams are
``None`` and the real clients are built lazily on first use (``None`` for the
DSQL provider makes :func:`galaxy_common.db.transaction` fall back to the
``GALAXY_DSQL_*`` environment configuration).
"""

from __future__ import annotations

import os
from typing import Any

from galaxy_common.db import ConnectionProvider
from galaxy_common.events import HubPublisher, Publisher
from galaxy_common.policy import PolicyClient

from billing_bridge.hub_adapter import (
    CatalogClient,
    HttpHubSeam,
    HubSeam,
    RegistryResolver,
)

__all__ = [
    "get_catalog",
    "get_hub_seam",
    "get_provider",
    "get_publisher",
    "get_registry_resolver",
    "get_secrets",
    "get_vp_client",
    "reset",
    "set_catalog",
    "set_hub_seam",
    "set_provider",
    "set_publisher",
    "set_registry_resolver",
    "set_secrets",
    "set_vp_client",
]

_provider: ConnectionProvider | None = None
_vp_client: PolicyClient | None = None
_secrets_client: Any | None = None
_publisher: Publisher | None = None
_hub_seam: HubSeam | None = None
_registry_resolver: RegistryResolver | None = None
_catalog: CatalogClient | None = None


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
    """The Secrets Manager client (lazy boto3 in production; the M2M token
    and the receiver callback HMAC secret)."""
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
        from billing_bridge import m2m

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


def get_hub_seam() -> HubSeam:
    """The integration-hub seam (design §4/D5 — the only code path to the
    billing system). The :class:`~billing_bridge.hub_adapter.HttpHubSeam` is
    built against the fixed ``GALAXY_HUB_URL`` **with the dedicated M2M
    bearer** — the hub's ``/invoke``//poll routes require it; tests inject a
    fake."""
    global _hub_seam
    if _hub_seam is None:
        from billing_bridge import m2m

        _hub_seam = HttpHubSeam(
            base_url=os.environ.get("GALAXY_HUB_URL", ""),
            token_provider=m2m.m2m_token_provider(),
        )
    return _hub_seam


def set_hub_seam(seam: HubSeam | None) -> None:
    global _hub_seam
    _hub_seam = seam


def get_registry_resolver() -> RegistryResolver:
    """The billing-system resolution client (D4 — the registry list of kind
    ``billing`` through the hub management API, with the M2M bearer)."""
    global _registry_resolver
    if _registry_resolver is None:
        from billing_bridge import m2m

        _registry_resolver = RegistryResolver(
            base_url=os.environ.get("GALAXY_HUB_URL", ""),
            token_provider=m2m.m2m_token_provider(),
        )
    return _registry_resolver


def set_registry_resolver(resolver: RegistryResolver | None) -> None:
    global _registry_resolver
    _registry_resolver = resolver


def get_catalog() -> CatalogClient:
    """The product-catalog client (D12 — the billability read, M2M bearer;
    reads are auth-only)."""
    global _catalog
    if _catalog is None:
        from billing_bridge import m2m

        _catalog = CatalogClient(
            base_url=os.environ.get("GALAXY_PRODUCT_CATALOG_URL", ""),
            token_provider=m2m.m2m_token_provider(),
        )
    return _catalog


def set_catalog(client: CatalogClient | None) -> None:
    global _catalog
    _catalog = client


def reset() -> None:
    """Restore the production seams (test teardown)."""
    global _provider, _vp_client, _secrets_client, _publisher
    global _hub_seam, _registry_resolver, _catalog
    _provider = None
    _vp_client = None
    _secrets_client = None
    _publisher = None
    _hub_seam = None
    _registry_resolver = None
    _catalog = None
