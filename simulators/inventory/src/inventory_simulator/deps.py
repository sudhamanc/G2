"""Injectable dependency seams for the inventory simulator (design §9).

The store, the Secrets Manager client (the API key and the registry entry's
callback secret) and the callback HTTP transport are reached through
module-level seams that unit tests replace with fakes. In production the
seams are ``None`` and the real clients are built lazily on first use.
"""

from __future__ import annotations

import os
from typing import Any

from inventory_simulator.store import InventorySimulatorStore

__all__ = [
    "get_secrets",
    "get_store",
    "reset",
    "set_secrets",
    "set_store",
]

_store: InventorySimulatorStore | None = None
_secrets_client: Any | None = None


def get_store() -> InventorySimulatorStore:
    """The simulator's run-state store (lazy boto3 in production)."""
    global _store
    if _store is None:
        table_name = os.environ.get("SIM_STATE_TABLE_NAME", "")
        if not table_name:
            raise RuntimeError("SIM_STATE_TABLE_NAME is required")
        _store = InventorySimulatorStore(table_name)
    return _store


def set_store(store: InventorySimulatorStore | None) -> None:
    global _store
    _store = store


def get_secrets() -> Any:
    """The Secrets Manager client (lazy boto3 in production)."""
    global _secrets_client
    if _secrets_client is None:
        import boto3

        _secrets_client = boto3.client("secretsmanager", region_name="us-east-2")
    return _secrets_client


def set_secrets(client: Any | None) -> None:
    global _secrets_client
    _secrets_client = client


def reset() -> None:
    """Restore the production seams (test teardown)."""
    global _store, _secrets_client
    _store = None
    _secrets_client = None
