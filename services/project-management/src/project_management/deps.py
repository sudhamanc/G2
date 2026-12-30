"""Injectable dependency seams (design §4 — thin parse → domain → map).

Every external edge the handlers touch — DSQL, Verified Permissions, Secrets
Manager (the M2M client secret), the hub publisher, the product-order read
client, the event-dedupe table — is reached through a module-level seam that
unit tests replace with a fake, so the whole component tests with no AWS. In
production the seams are ``None`` and the real clients are built lazily on
first use (``None`` for the DSQL provider makes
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
    "get_order_client",
    "get_party_client",
    "get_provider",
    "get_publisher",
    "get_s3",
    "get_secrets",
    "get_ssm",
    "get_vp_client",
    "reset",
    "set_dedupe_client",
    "set_order_client",
    "set_party_client",
    "set_provider",
    "set_publisher",
    "set_s3",
    "set_secrets",
    "set_ssm",
    "set_vp_client",
]

_provider: ConnectionProvider | None = None
_vp_client: PolicyClient | None = None
_secrets_client: Any | None = None
_publisher: Publisher | None = None
_order_client: Any | None = None
_party_client: Any | None = None
_dedupe_client: Any | None = None
_s3_client: Any | None = None
_ssm_client: Any | None = None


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
        from project_management import m2m

        _publisher = HubPublisher(
            token_provider=m2m.m2m_token_provider(),
            url=os.environ.get("GALAXY_HUB_PUBLISH_URL", ""),
        )
    return _publisher


def set_publisher(publisher: Publisher | None) -> None:
    global _publisher
    _publisher = publisher


def get_order_client() -> Any:
    """The product-order read client (lazy in production; tests inject a fake
    — design §3). The base URL is read through
    :func:`project_management.config.product_ordering_base_url` — the single
    configuration seam (fixed, never caller-supplied)."""
    global _order_client
    if _order_client is None:
        from project_management import config, order_client

        _order_client = order_client.OrderClient(
            base_url=config.product_ordering_base_url()
        )
    return _order_client


def set_order_client(client: Any | None) -> None:
    global _order_client
    _order_client = client


def get_party_client() -> Any:
    """The party-account customer-reference resolution client (lazy in
    production; tests inject a fake — design §3 step 2/D12). The base URL is
    read through :func:`project_management.config.party_account_base_url` —
    the single configuration seam (fixed, never caller-supplied)."""
    global _party_client
    if _party_client is None:
        from project_management import config, party_client

        _party_client = party_client.PartyAccountClient(
            base_url=config.party_account_base_url()
        )
    return _party_client


def set_party_client(client: Any | None) -> None:
    global _party_client
    _party_client = client


def get_dedupe_client() -> Any:
    """The DynamoDB client for the shared event-dedupe table (lazy boto3 in
    production; tests inject a fake — the service-ordering pattern)."""
    global _dedupe_client
    if _dedupe_client is None:
        import boto3

        _dedupe_client = boto3.resource("dynamodb", region_name="us-east-2")
    return _dedupe_client


def set_dedupe_client(client: Any | None) -> None:
    global _dedupe_client
    _dedupe_client = client


def get_s3() -> Any:
    """The S3 client for the report export (lazy boto3 in production; tests
    inject a fake — add-project-reporting-and-appointments, design §6). The
    router role's grant is scoped to the documents bucket's
    ``project-reports/*`` prefix. The explicit regional ``endpoint_url`` is
    required (PM-DEFECT-3): without it botocore's presign path emits the
    global S3 host while signing with a regional credential scope, which S3
    rejects with 400 ``AuthorizationQueryParametersError``. Addressing is
    pinned to virtual-hosted (TM-1): the presigned PUT URL the portal fetches
    then carries ``https://<bucket>.s3.<region>.amazonaws.com/<key>``, the
    exact host its CSP ``connect-src`` allows (path-style is blocked by the
    browser before the upload is sent)."""
    global _s3_client
    if _s3_client is None:
        import boto3
        from botocore.config import Config

        from project_management import config

        region = config.aws_region()
        _s3_client = boto3.client(
            "s3",
            region_name=region,
            endpoint_url=f"https://s3.{region}.amazonaws.com",
            config=Config(s3={"addressing_style": "virtual"}),
        )
    return _s3_client


def set_s3(client: Any | None) -> None:
    global _s3_client
    _s3_client = client


def get_ssm() -> Any:
    """The SSM Parameter Store client for the upload policy (lazy boto3 in
    production; tests inject a fake — add-project-documents-and-notes, design
    › Configuration). The router role's grant is scoped to the single
    ``document-policy`` parameter ARN."""
    global _ssm_client
    if _ssm_client is None:
        import boto3

        _ssm_client = boto3.client("ssm", region_name="us-east-2")
    return _ssm_client


def set_ssm(client: Any | None) -> None:
    global _ssm_client
    _ssm_client = client


def reset() -> None:
    """Restore the production seams (test teardown)."""
    global _provider, _vp_client, _secrets_client, _publisher, _order_client
    global _party_client, _dedupe_client, _s3_client, _ssm_client
    _provider = None
    _vp_client = None
    _secrets_client = None
    _publisher = None
    _order_client = None
    _party_client = None
    _dedupe_client = None
    _s3_client = None
    _ssm_client = None
