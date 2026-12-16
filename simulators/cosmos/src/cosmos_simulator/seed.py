"""The Cosmos seed data (design §7 — task 6.2).

The get-or-create seed: ``CONFIG#global`` created **only if absent** (a
redeploy never wipes an operator's configuration); the ``WORKTYPE#`` /
``SCENARIO#`` definitions put (identical data every deploy — safe to
re-put). The runtime ``POST /_sim/cosmos/seed`` re-runs the same logic.
"""

from __future__ import annotations

from dataclasses import dataclass

from fulfillment_core.history import seed
from fulfillment_core.seed_data import default_config
from fulfillment_core.store import FulfillmentStore

from cosmos_simulator.profile import COSMO_PROFILE

__all__ = ["SeedSummary", "default_config", "seed_all"]


@dataclass(frozen=True)
class SeedSummary:
    """The seeded counts (the CFN response's ``Data``)."""

    config_created: bool
    work_types: int
    scenarios: int


def seed_all(store: FulfillmentStore) -> SeedSummary:
    """Run the get-or-create seed for the Cosmos profile."""
    result = seed(store, COSMO_PROFILE, default_config=default_config())
    return SeedSummary(
        config_created=bool(result["configCreated"]),
        work_types=int(result["workTypes"]),
        scenarios=int(result["scenarios"]),
    )
