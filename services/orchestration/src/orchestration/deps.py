"""Dependency seams for the orchestration handlers (design › Handlers).

Construction-injection seams the router, coordinator and durable execution
share: connection provider (DSQL), Verified Permissions client, Secrets
Manager (the M2M client secret), the hub publisher, the upstream
(service-ordering) and catalog (service-catalog) clients, the Lambda client
(control callbacks + coordinator re-invoke) and the plan-item function ARN.
Tests replace every seam with a fake, so the whole component tests with no
AWS. In production the seams are ``None`` and the real clients are built
lazily on first use (``None`` for the DSQL provider makes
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
    "get_catalog_client",
    "get_dedupe_client",
    "get_hub_client",
    "get_lambda_client",
    "get_product_ordering_client",
    "get_provider",
    "get_publisher",
    "get_secrets",
    "get_upstream_client",
    "get_vp_client",
    "plan_item_function_arn",
    "reset",
    "set_catalog_client",
    "set_dedupe_client",
    "set_hub_client",
    "set_lambda_client",
    "set_product_ordering_client",
    "set_provider",
    "set_publisher",
    "set_secrets",
    "set_upstream_client",
    "set_vp_client",
]

_provider: ConnectionProvider | None = None
_vp_client: PolicyClient | None = None
_secrets_client: Any | None = None
_publisher: Publisher | None = None
_upstream_client: Any | None = None
_catalog_client: Any | None = None
_lambda_client: Any | None = None
_dedupe_client: Any | None = None
_product_ordering_client: Any | None = None
_hub_client: Any | None = None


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
        from orchestration import m2m

        _publisher = HubPublisher(
            token_provider=m2m.m2m_token_provider(),
            url=os.environ.get("GALAXY_HUB_PUBLISH_URL", ""),
        )
    return _publisher


def set_publisher(publisher: Publisher | None) -> None:
    global _publisher
    _publisher = publisher


def get_upstream_client() -> Any:
    """The service-ordering read client (lazy in production; tests inject a
    fake — the event is a trigger, not a data source, ADR-0015)."""
    global _upstream_client
    if _upstream_client is None:
        from orchestration import upstream_client

        _upstream_client = upstream_client.ServiceOrderingClient(
            base_url=os.environ.get("GALAXY_SERVICE_ORDERING_API_URL", ""),
        )
    return _upstream_client


def set_upstream_client(client: Any | None) -> None:
    global _upstream_client
    _upstream_client = client


def get_catalog_client() -> Any:
    """The service-catalog pattern-resolution client (lazy in production;
    tests inject a fake)."""
    global _catalog_client
    if _catalog_client is None:
        from orchestration import catalog_client

        _catalog_client = catalog_client.CatalogClient(
            base_url=os.environ.get("GALAXY_SERVICE_CATALOG_API_URL", ""),
        )
    return _catalog_client


def set_catalog_client(client: Any | None) -> None:
    global _catalog_client
    _catalog_client = client


def get_lambda_client() -> Any:
    """The AWS Lambda client (lazy boto3 in production): control callbacks
    (``SendDurableExecutionCallbackSuccess`` on the plan-item function) and
    the coordinator re-invoke (async ``InvokeFunction`` with
    ``DurableExecutionName``). Tests inject a fake."""
    global _lambda_client
    if _lambda_client is None:
        import boto3

        _lambda_client = boto3.client("lambda", region_name="us-east-2")
    return _lambda_client


def set_lambda_client(client: Any | None) -> None:
    global _lambda_client
    _lambda_client = client


def get_dedupe_client() -> Any:
    """The DynamoDB **resource** client for the shared event-dedupe table
    (lazy boto3 in production; tests inject a fake — the raw-value item
    surface the conditional-claim pattern uses)."""
    global _dedupe_client
    if _dedupe_client is None:
        import boto3

        _dedupe_client = boto3.resource("dynamodb", region_name="us-east-2")
    return _dedupe_client


def set_dedupe_client(client: Any | None) -> None:
    global _dedupe_client
    _dedupe_client = client


def get_hub_client() -> Any:
    """The integration-hub seam client (lazy in production; tests inject a
    fake): ``/invoke`` (with ``callbackId`` for durable mode) + ``/poll``."""
    global _hub_client
    if _hub_client is None:
        from orchestration import hub_client

        _hub_client = hub_client.HubClient(
            base_url=os.environ.get("GALAXY_HUB_URL", ""),
        )
    return _hub_client


def set_hub_client(client: Any | None) -> None:
    global _hub_client
    _hub_client = client


def get_product_ordering_client() -> Any:
    """The product-ordering client (lazy in production; tests inject a fake —
    the revision branch reads the revised product order and sends product
    fulfillment reports)."""
    global _product_ordering_client
    if _product_ordering_client is None:
        from orchestration import upstream_client

        _product_ordering_client = upstream_client.ProductOrderingClient(
            base_url=os.environ.get("GALAXY_PRODUCT_ORDERING_API_URL", ""),
        )
    return _product_ordering_client


def set_product_ordering_client(client: Any | None) -> None:
    global _product_ordering_client
    _product_ordering_client = client


def plan_item_function_arn() -> str:
    """The plan-item durable function's **qualified alias** ARN
    (``GALAXY_PLAN_ITEM_FUNCTION_ARN`` — invocations use the qualified ARN,
    AGENTS.md §8.3)."""
    arn = os.environ.get("GALAXY_PLAN_ITEM_FUNCTION_ARN", "")
    if not arn:
        raise RuntimeError("GALAXY_PLAN_ITEM_FUNCTION_ARN is required")
    return arn


def reset() -> None:
    """Restore the production seams (test teardown)."""
    global _provider, _vp_client, _secrets_client, _publisher
    global _upstream_client, _catalog_client, _lambda_client
    global _dedupe_client, _product_ordering_client, _hub_client
    _provider = None
    _vp_client = None
    _secrets_client = None
    _publisher = None
    _upstream_client = None
    _catalog_client = None
    _lambda_client = None
    _dedupe_client = None
    _product_ordering_client = None
    _hub_client = None
