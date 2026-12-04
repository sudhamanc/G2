"""Injectable dependency seams (design › Handlers — thin parse → domain → map).

Every external edge the handlers touch — DSQL, Cognito, Verified Permissions —
is reached through a module-level seam that unit tests replace with a fake, so
the whole component tests with no AWS. In production the seams are ``None``
and the real clients are built lazily on first use (``None`` for the DSQL
provider makes :func:`galaxy_common.db.transaction` fall back to the
``GALAXY_DSQL_*`` environment configuration).
"""

from __future__ import annotations

from galaxy_common.db import ConnectionProvider
from galaxy_common.policy import PolicyClient

from identity_access.cognito import Boto3CognitoClient, CognitoClient

__all__ = [
    "get_cognito",
    "get_provider",
    "get_vp_client",
    "reset",
    "set_cognito",
    "set_provider",
    "set_vp_client",
]

_provider: ConnectionProvider | None = None
_cognito: CognitoClient | None = None
_vp_client: PolicyClient | None = None


def get_provider() -> ConnectionProvider | None:
    """The DSQL connection provider (None → the ``GALAXY_DSQL_*`` default)."""
    return _provider


def set_provider(provider: ConnectionProvider | None) -> None:
    global _provider
    _provider = provider


def get_cognito() -> CognitoClient:
    """The Cognito admin client (lazy boto3 in production)."""
    global _cognito
    if _cognito is None:
        _cognito = Boto3CognitoClient()
    return _cognito


def set_cognito(client: CognitoClient | None) -> None:
    global _cognito
    _cognito = client


def get_vp_client() -> PolicyClient | None:
    """The policy decision client (None → the lazy boto3 VP client)."""
    return _vp_client


def set_vp_client(client: PolicyClient | None) -> None:
    global _vp_client
    _vp_client = client


def reset() -> None:
    """Restore the production seams (test teardown)."""
    set_provider(None)
    set_cognito(None)
    set_vp_client(None)
