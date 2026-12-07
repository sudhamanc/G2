"""The ``party-simulator-state`` DynamoDB store (design §8).

Implemented in task 7.1: single on-demand table, PK ``pk`` (S) / SK ``sk`` (S),
GSI ``gsi1`` on ``entity`` + ``created_at`` epoch millis (the CPQ-simulator
store pattern). Items: ``CONFIG#current``, the ``SEED#*`` snapshots (never
mutated — the ``stale-data`` serve-seed source) and the live
``CUSTOMER#``/``PARTY_ROLE#``/``BILLING_ACCOUNT#`` records.
"""

from __future__ import annotations

from typing import Any

__all__ = ["PartySimulatorStore"]


class PartySimulatorStore:
    """The simulator's run-state store (task 7.1)."""

    def __init__(self, table_name: str, *, resource: Any | None = None) -> None:
        self._table_name = table_name

    @property
    def table_name(self) -> str:
        return self._table_name
