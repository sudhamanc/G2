"""Injectable dependency seams (design §5 — thin parse → domain → map).

Every external edge the handlers touch — DSQL, Verified Permissions, Secrets
Manager (the M2M client secret), the hub publisher, the product-order and
service-catalog clients, the dedupe table — is reached through a module-level
seam that unit tests replace with a fake, so the whole component tests with no
AWS. In production the seams are ``None`` and the real clients are built lazily
on first use (``None`` for the DSQL provider makes
:func:`galaxy_common.db.transaction` fall back to the ``GALAXY_DSQL_*``
environment configuration).
"""

from __future__ import annotations

import os
from typing import Any

from galaxy_common.db import ConnectionProvider
from galaxy_common.events import HubPublisher, Publisher
from galaxy_common.policy import PolicyClient

__all__ = [
    "get_dedupe_client",
    "get_product_order_client",
    "get_provider",
    "get_publisher",
    "get_secrets",
    "get_service_catalog_client",
    "get_vp_client",
    "reset",
    "set_dedupe_client",
    "set_product_order_client",
    "set_provider",
    "set_publisher",
    "set_secrets",
    "set_service_catalog_client",
    "set_vp_client",
]

_provider: ConnectionProvider | None = None
_vp_client: PolicyClient | None = None
_secrets_client: Any | None = None
_publisher: Publisher | None = None
_product_order_client: Any | None = None
_service_catalog_client: Any | None = None
_dedupe_client: Any | None = None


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
        from service_ordering import m2m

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


def get_product_order_client() -> Any:
    """The product-order read client (lazy in production; tests inject a fake
    — design §4)."""
    global _product_order_client
    if _product_order_client is None:
        from service_ordering import product_order_client

        _product_order_client = product_order_client.ProductOrderClient(
            base_url=os.environ.get("GALAXY_PRODUCT_ORDERING_API_URL", ""),
        )
    return _product_order_client


def set_product_order_client(client: Any | None) -> None:
    global _product_order_client
    _product_order_client = client


def get_service_catalog_client() -> Any:
    """The service-catalog evaluation/spec read client (lazy in production;
    tests inject a fake — design §4)."""
    global _service_catalog_client
    if _service_catalog_client is None:
        from service_ordering import service_catalog_client

        _service_catalog_client = service_catalog_client.ServiceCatalogClient(
            base_url=os.environ.get("GALAXY_SERVICE_CATALOG_API_URL", ""),
        )
    return _service_catalog_client


def set_service_catalog_client(client: Any | None) -> None:
    global _service_catalog_client
    _service_catalog_client = client


def get_dedupe_client() -> Any:
    """The DynamoDB client for the shared event-dedupe table (lazy boto3
    **resource** in production — the resource API accepts raw Python item
    values, the demo-consumer pattern; tests inject a fake or moto — design
    §6)."""
    global _dedupe_client
    if _dedupe_client is None:
        import boto3

        _dedupe_client = boto3.resource("dynamodb", region_name="us-east-2")
    return _dedupe_client


def set_dedupe_client(client: Any | None) -> None:
    global _dedupe_client
    _dedupe_client = client


def reset() -> None:
    """Restore the production seams (test teardown)."""
    global _provider, _vp_client, _secrets_client, _publisher
    global _product_order_client, _service_catalog_client, _dedupe_client
    _provider = None
    _vp_client = None
    _secrets_client = None
    _publisher = None
    _product_order_client = None
    _service_catalog_client = None
    _dedupe_client = None
