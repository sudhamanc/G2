"""The seeded demo records and the default run configuration (design §8).

Implemented in task 7.1: the idempotent get-or-create seed. The seeded
customers' external ids are **aligned with the identity-access demo customer
keys** (``customer-a``, ``customer-b`` — D7/ADR-0011) so the delivered PM→
customer-A assignment scopes party-account's data with no change to
identity-access. The seed snapshots are never mutated (the ``stale-data``
serve-seed source).
"""

from __future__ import annotations

from typing import Any

__all__ = ["DEFAULT_CONFIG", "seed_items"]

#: The default run configuration (contract › SimulatorConfig).
DEFAULT_CONFIG: dict[str, Any] = {
    "scenario": "happy",
    "latencyMs": None,
    "failureRate": None,
    "seed": "party-demo-seed",
}


def seed_items() -> dict[str, list[dict[str, Any]]]:
    """The seeded demo records (task 7.1)."""
    raise NotImplementedError("task 7.1")
