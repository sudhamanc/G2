"""Injectable dependency seams (design › Handlers — thin parse → domain →
map).

Every external edge the handlers touch — DSQL, the identity-directory DSQL
(board m-2674; ADR-0034), Verified Permissions, Secrets Manager, the hub
publisher, the consumed-event/run-lock DynamoDB tables, the three upstream read
clients, the email transport, the AppSync publisher, the sweep-function invoker
— is reached through a module-level seam that unit tests replace with a fake,
so the whole component tests with no AWS. In production the seams are ``None``
and the real clients are built lazily on first use (``None`` for the DSQL
provider makes :func:`galaxy_common.db.transaction` fall back to the
``GALAXY_DSQL_*`` environment configuration; the directory provider instead
**requires** ``GALAXY_DIRECTORY_DSQL_*`` — see :func:`get_directory_provider`).
"""

from __future__ import annotations

import os
from typing import Any

from galaxy_common.db import ConnectionProvider, directory_provider_from_env
from galaxy_common.events import HubPublisher, Publisher
from galaxy_common.policy import PolicyClient

__all__ = [
    "get_appsync",
    "get_dedupe_client",
    "get_directory_provider",
    "get_identity_client",
    "get_order_client",
    "get_pm_client",
    "get_provider",
    "get_publisher",
    "get_run_lock_client",
    "get_secrets",
    "get_sweep_invoker",
    "get_transport",
    "get_vp_client",
    "reset",
    "set_appsync",
    "set_dedupe_client",
    "set_directory_provider",
    "set_identity_client",
    "set_order_client",
    "set_pm_client",
    "set_provider",
    "set_publisher",
    "set_run_lock_client",
    "set_secrets",
    "set_sweep_invoker",
    "set_transport",
    "set_vp_client",
]

_provider: ConnectionProvider | None = None
_directory_provider: ConnectionProvider | None = None
_vp_client: PolicyClient | None = None
_secrets_client: Any | None = None
_publisher: Publisher | None = None
_dedupe_client: Any | None = None
_run_lock_client: Any | None = None
_order_client: Any | None = None
_pm_client: Any | None = None
_identity_client: Any | None = None
_transport: Any | None = None
_appsync: Any | None = None
_sweep_invoker: Any | None = None


def get_provider() -> ConnectionProvider | None:
    """The DSQL connection provider (None → the ``GALAXY_DSQL_*`` default)."""
    return _provider


def set_provider(provider: ConnectionProvider | None) -> None:
    global _provider
    _provider = provider


def get_directory_provider() -> ConnectionProvider:
    """The identity-directory connection provider (board m-2674; ADR-0034).

    In production built from the ``GALAXY_DIRECTORY_DSQL_*`` env (the shared
    Foundation cluster — the ICA-12 directory posture every other component
    holds). **Required** for this component: a missing host fails loudly with a
    ``RuntimeError`` naming the variable — a silent fallback to the dedicated
    cluster would reproduce the ``UndefinedTable`` defect (the dedicated
    cluster does not host the identity directory tables). Tests inject a fake
    via :func:`set_directory_provider`.
    """
    if _directory_provider is not None:
        return _directory_provider
    provider = directory_provider_from_env()
    if provider is None:
        raise RuntimeError(
            "GALAXY_DIRECTORY_DSQL_HOST is required for notifications "
            "identity-directory access (the dedicated cluster cannot host "
            "the identity directory tables)"
        )
    return provider


def set_directory_provider(provider: ConnectionProvider | None) -> None:
    global _directory_provider
    _directory_provider = provider


def get_vp_client() -> PolicyClient | None:
    """The policy decision client (None → the lazy boto3 VP client)."""
    return _vp_client


def set_vp_client(client: PolicyClient | None) -> None:
    global _vp_client
    _vp_client = client


def get_secrets() -> Any:
    """The Secrets Manager client (lazy boto3 in production; the M2M token,
    the capture API key and the AppSync key)."""
    global _secrets_client
    if _secrets_client is None:
        import boto3

        from notifications import config

        _secrets_client = boto3.client(
            "secretsmanager", region_name=config.aws_region()
        )
    return _secrets_client


def set_secrets(client: Any | None) -> None:
    global _secrets_client
    _secrets_client = client


def get_publisher() -> Publisher:
    """The hub publisher (lazy :class:`HubPublisher` with the M2M token in
    production; tests inject a fake)."""
    global _publisher
    if _publisher is None:
        from notifications import m2m

        _publisher = HubPublisher(
            token_provider=m2m.m2m_token_provider(),
            url=os.environ.get("GALAXY_HUB_PUBLISH_URL", ""),
        )
    return _publisher


def set_publisher(publisher: Publisher | None) -> None:
    global _publisher
    _publisher = publisher


def get_dedupe_client() -> Any:
    """The DynamoDB client for the consumed-event dedup table (lazy boto3 in
    production; tests inject a fake — the project-management pattern)."""
    global _dedupe_client
    if _dedupe_client is None:
        import boto3

        from notifications import config

        _dedupe_client = boto3.resource("dynamodb", region_name=config.aws_region())
    return _dedupe_client


def set_dedupe_client(client: Any | None) -> None:
    global _dedupe_client
    _dedupe_client = client


def get_run_lock_client() -> Any:
    """The DynamoDB client for the sweep run-lock table (lazy boto3 in
    production; tests inject a fake)."""
    global _run_lock_client
    if _run_lock_client is None:
        import boto3

        from notifications import config

        _run_lock_client = boto3.resource("dynamodb", region_name=config.aws_region())
    return _run_lock_client


def set_run_lock_client(client: Any | None) -> None:
    global _run_lock_client
    _run_lock_client = client


def get_order_client() -> Any:
    """The product-order read client (the projectPm chain — lazy in
    production; tests inject a fake)."""
    global _order_client
    if _order_client is None:
        from notifications import config, resolution

        _order_client = resolution.UpstreamClient(
            base_url=config.product_ordering_api_url()
        )
    return _order_client


def set_order_client(client: Any | None) -> None:
    global _order_client
    _order_client = client


def get_pm_client() -> Any:
    """The project-management read client (the sweep task reads — lazy in
    production; tests inject a fake)."""
    global _pm_client
    if _pm_client is None:
        from notifications import config, resolution

        _pm_client = resolution.UpstreamClient(
            base_url=config.project_management_api_url()
        )
    return _pm_client


def set_pm_client(client: Any | None) -> None:
    global _pm_client
    _pm_client = client


def get_identity_client() -> Any:
    """The identity-access read client (role holders, user emails,
    customerAssignment — lazy in production; tests inject a fake)."""
    global _identity_client
    if _identity_client is None:
        from notifications import config, resolution

        _identity_client = resolution.UpstreamClient(
            base_url=config.identity_access_api_url()
        )
    return _identity_client


def set_identity_client(client: Any | None) -> None:
    global _identity_client
    _identity_client = client


def get_transport() -> Any:
    """The email transport (lazy build from ``GALAXY_EMAIL_TRANSPORT``; tests
    inject a fake)."""
    global _transport
    if _transport is None:
        from notifications import transport

        _transport = transport.build_transport()
    return _transport


def set_transport(value: Any | None) -> None:
    global _transport
    _transport = value


def get_appsync() -> Any:
    """The AppSync Events publisher (lazy; ``None`` when the config pair is
    absent — D7 no-op)."""
    global _appsync
    if _appsync is None:
        from notifications import announce

        _appsync = announce.build_publisher()
    return _appsync


def set_appsync(publisher: Any | None) -> None:
    global _appsync
    _appsync = publisher


def get_sweep_invoker() -> Any:
    """The async sweep-function invoker (the on-demand trigger — lazy boto3
    Lambda client in production; tests inject a fake)."""
    global _sweep_invoker
    if _sweep_invoker is None:
        import boto3

        from notifications import config

        _sweep_invoker = boto3.client("lambda", region_name=config.aws_region())
    return _sweep_invoker


def set_sweep_invoker(client: Any | None) -> None:
    global _sweep_invoker
    _sweep_invoker = client


def reset() -> None:
    """Restore the production seams (test teardown)."""
    global _provider, _directory_provider, _vp_client, _secrets_client, _publisher
    global _dedupe_client, _run_lock_client, _order_client, _pm_client
    global _identity_client, _transport, _appsync, _sweep_invoker
    _provider = None
    _directory_provider = None
    _vp_client = None
    _secrets_client = None
    _publisher = None
    _dedupe_client = None
    _run_lock_client = None
    _order_client = None
    _pm_client = None
    _identity_client = None
    _transport = None
    _appsync = None
    _sweep_invoker = None
