"""Injectable dependency seams (design §9 — thin parse → domain → map).

Every external edge the handlers touch — DSQL, Verified Permissions, Secrets
Manager (the M2M client secret and the profile's referenced model secret),
the hub publisher, and the connectivity probe's DNS resolver and HTTP
transport — is reached through a module-level seam that unit tests replace
with a fake, so the whole component tests with no AWS. In production the
seams are ``None`` and the real clients are built lazily on first use
(``None`` for the DSQL provider makes :func:`galaxy_common.db.transaction`
fall back to the ``GALAXY_DSQL_*`` environment configuration).
"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

from galaxy_common.db import ConnectionProvider
from galaxy_common.events import HubPublisher, Publisher
from galaxy_common.policy import PolicyClient

__all__ = [
    "get_provider",
    "get_publisher",
    "get_resolver",
    "get_secrets",
    "get_transport",
    "get_vp_client",
    "reset",
    "set_provider",
    "set_publisher",
    "set_resolver",
    "set_secrets",
    "set_transport",
    "set_vp_client",
]

_provider: ConnectionProvider | None = None
_vp_client: PolicyClient | None = None
_secrets_client: Any | None = None
_publisher: Publisher | None = None
#: The probe's DNS resolver seam (``socket.getaddrinfo`` shape; None → real).
_resolver: Callable[[str, int], list[tuple[Any, ...]]] | None = None
#: The probe's HTTP transport seam (None → the pinned HTTPS client).
_transport: Any | None = None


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
    """The Secrets Manager client (lazy boto3 in production; tests inject a
    fake — the M2M token read and the connectivity probe's value fetch)."""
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
        from model_registry import m2m

        _publisher = HubPublisher(
            token_provider=m2m.m2m_token_provider(),
            url=os.environ.get("GALAXY_HUB_PUBLISH_URL", ""),
        )
    return _publisher


def set_publisher(publisher: Publisher | None) -> None:
    global _publisher
    _publisher = publisher


def get_resolver() -> Callable[[str, int], list[tuple[Any, ...]]] | None:
    """The probe's DNS resolver seam (None → ``socket.getaddrinfo``)."""
    return _resolver


def set_resolver(resolver: Callable[[str, int], list[tuple[Any, ...]]] | None) -> None:
    global _resolver
    _resolver = resolver


def get_transport() -> Any | None:
    """The probe's HTTP transport seam (None → the pinned HTTPS client)."""
    return _transport


def set_transport(transport: Any | None) -> None:
    global _transport
    _transport = transport


def reset() -> None:
    """Restore the production seams (test teardown)."""
    global _provider, _vp_client, _secrets_client, _publisher, _resolver, _transport
    _provider = None
    _vp_client = None
    _secrets_client = None
    _publisher = None
    _resolver = None
    _transport = None
