"""Injectable dependency seams for the party simulator (design §8).

The run-state store is the primary external edge; unit tests replace it with a
fake (or drive it against moto). The ``sleep`` and ``random`` seams make the
injected latency and failure-rate deterministic in tests. In production the
seams are ``None`` and the real implementations are used.
"""

from __future__ import annotations

import random as _random_module
import time
from collections.abc import Callable
from typing import Any

from party_simulator import config

__all__ = [
    "get_random",
    "get_sleep",
    "get_store",
    "reset",
    "set_random",
    "set_sleep",
    "set_store",
]

_store: Any | None = None
_sleep: Callable[[float], None] = time.sleep
_random: Any = _random_module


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


def get_sleep() -> Callable[[float], None]:
    """The sleep used for injected latency (tests replace it)."""
    return _sleep


def set_sleep(fn: Callable[[float], None] | None) -> None:
    global _sleep
    _sleep = fn if fn is not None else time.sleep


def get_random() -> Any:
    """The random source used for the failure rate (tests replace it)."""
    return _random


def set_random(source: Any | None) -> None:
    global _random
    _random = source if source is not None else _random


def reset() -> None:
    """Restore the production seams (test teardown)."""
    global _store, _sleep, _random
    _store = None
    _sleep = time.sleep
    _random = _random_module
