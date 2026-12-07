"""Injectable dependency seams for the party simulator (design §8).

The run-state store is the only external edge; unit tests replace it with a
fake (or drive it against moto). In production the seam is ``None`` and the
real store is built lazily on first use.
"""

from __future__ import annotations

from typing import Any

from party_simulator import config

__all__ = ["get_store", "reset", "set_store"]

_store: Any | None = None


def get_store() -> Any:
    """The run-state store (built lazily from ``PARTY_STATE_TABLE_NAME``)."""
    global _store
    if _store is None:
        from party_simulator.store import PartySimulatorStore

        table = config.state_table_name()
        if not table:
            raise RuntimeError(
                "PARTY_STATE_TABLE_NAME is required for the party simulator store"
            )
        _store = PartySimulatorStore(table)
    return _store


def set_store(store: Any | None) -> None:
    global _store
    _store = store


def reset() -> None:
    """Restore the production seams (test teardown)."""
    global _store
    _store = None
