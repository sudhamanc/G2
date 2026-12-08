"""Injectable dependency seams (design §5 — thin parse → domain → map).

Every external edge the handlers touch — DSQL, Verified Permissions, Secrets
Manager (the M2M client secret and the receiver callback HMAC secret), the hub
publisher and the integration-hub seam — is reached through a module-level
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

from inventory_sync.hub_adapter import HttpHubSeam, HubSeam

__all__ = [
    "get_hub_seam",
    "get_provider",
    "get_publisher",
    "get_secrets",
    "get_vp_client",
    "reset",
    "set_hub_seam",
    "set_provider",
    "set_publisher",
    "set_secrets",
    "set_vp_client",
]

_provider: ConnectionProvider | None = None
_vp_client: PolicyClient | None = None
_secrets_client: Any | None = None
_publisher: Publisher | None = None
_hub_seam: HubSeam | None = None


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
        from inventory_sync import m2m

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
    """The integration-hub seam (design §4/D5 — the only code path to external
    systems). ``GALAXY_HUB_SEAM=http`` builds the :class:`HttpHubSeam` against
    the fixed ``GALAXY_HUB_URL`` **with the dedicated M2M bearer** — the hub's
    ``/invoke``//poll routes require it (ADR-0016; design §11 trust boundary 4;
    SEC-IS-01/REV-IS-1); tests inject a fake (the test-scoped stub lives under
    ``tests/`` and is never deployed)."""
    global _hub_seam
    if _hub_seam is None:
        seam_mode = os.environ.get("GALAXY_HUB_SEAM", "http")
        if seam_mode == "http":
            from inventory_sync import m2m

            _hub_seam = HttpHubSeam(
                base_url=os.environ.get("GALAXY_HUB_URL", ""),
                token_provider=m2m.m2m_token_provider(),
            )
        else:
            raise RuntimeError(
                "GALAXY_HUB_SEAM must be 'http' in production — the test-scoped "
                "stub is test-only and never deployed (design §4)"
            )
    return _hub_seam


def set_hub_seam(seam: HubSeam | None) -> None:
    global _hub_seam
    _hub_seam = seam


def reset() -> None:
    """Restore the production seams (test teardown)."""
    global _provider, _vp_client, _secrets_client, _publisher, _hub_seam
    _provider = None
    _vp_client = None
    _secrets_client = None
    _publisher = None
    _hub_seam = None
