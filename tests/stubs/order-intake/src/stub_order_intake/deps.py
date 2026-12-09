"""Injectable dependency seams for the stub receiver (design §7).

The run-state store is reached through a module-level seam that unit tests
replace with a fake. In production the seam is ``None`` and the real
implementation is built lazily on first use from ``STUB_ORDERS_TABLE_NAME``.
"""

from __future__ import annotations

import os

from galaxy_common.auth import AuthConfig

from stub_order_intake.store import StubOrdersStore

__all__ = ["get_store", "reset", "set_store", "stub_auth_config"]

_store: StubOrdersStore | None = None


def get_store() -> StubOrdersStore:
    """The ``stub-orders`` store (built lazily from ``STUB_ORDERS_TABLE_NAME``)."""
    global _store
    if _store is None:
        table = os.environ.get("STUB_ORDERS_TABLE_NAME", "")
        if not table:
            raise RuntimeError(
                "STUB_ORDERS_TABLE_NAME is required for the order-intake stub store"
            )
        _store = StubOrdersStore(table)
    return _store


def set_store(store: StubOrdersStore | None) -> None:
    global _store
    _store = store


def reset() -> None:
    """Drop every seam (test isolation)."""
    global _store
    _store = None


def stub_auth_config() -> AuthConfig:
    """The stub's M2M auth config (audience = the simulator's client id).

    Built from the ``GALAXY_AUTH_*`` variables the OrderIntakeStub stack sets;
    the audience is the CPQ simulator's dedicated M2M client id (design §6c),
    so only the simulator's tokens are accepted (T-10).
    """
    issuer = os.environ.get("GALAXY_AUTH_ISSUER", "")
    jwks_url = os.environ.get("GALAXY_AUTH_JWKS_URL")
    if not jwks_url and issuer:
        jwks_url = f"{issuer.rstrip('/')}/.well-known/jwks.json"
    audience_raw = os.environ.get("GALAXY_AUTH_AUDIENCE", "")
    audience = tuple(part.strip() for part in audience_raw.split(",") if part.strip())
    return AuthConfig(issuer=issuer, audience=audience, jwks_url=jwks_url or "")
