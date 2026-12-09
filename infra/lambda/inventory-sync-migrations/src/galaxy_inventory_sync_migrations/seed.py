"""Seed step for the inventory-sync migration custom resource (add-inventory-sync task 8.2).

After the bundled migrations run, this seeds the **three inventory assignments**
(design › §2 ``inventory_assignment`` / Migration Plan step 5):

- ``product``  → the inventory simulator's registry entry (``inventory-simulator``),
- ``service``  → the inventory simulator's registry entry (``inventory-simulator``),
- ``resource`` → ``NULL`` (the explicit unassigned marker — the spec's
  "unassigned inventory type is rejected" scenario uses resource).

Every insert is ``ON CONFLICT (inventory_type) DO NOTHING`` (the delivered
service-catalog seed pattern): an existing row is **never overwritten**, so a
re-deploy cannot wipe an operator's assignment change (the CPQ seed's
get-or-create guarantee). The seed is DML, so it runs in its own transaction
after the DDL migrations (DSQL rule 9: never mix DDL and DML in one
transaction).

The registry-entry id ``inventory-simulator`` is fixed by design (§9: the
simulator is registered as the source of truth for product and service
inventory; the contracts' ``assignedSystemId`` examples use the same id).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol

__all__ = ["SEED_SYSTEM_ID", "seed_assignments"]

#: The inventory simulator's registry-entry id (design › §9; the contracts'
#: ``assignedSystemId`` examples). product + service point at it; resource is
#: seeded NULL (the explicit unassigned marker).
SEED_SYSTEM_ID = "inventory-simulator"

#: Who the seed row is attributed to (the ``updated_by`` audit column).
SEED_UPDATED_BY = "migration-seed"

_INSERT_ASSIGNMENT = (
    "INSERT INTO inventory_assignment (inventory_type, system_id, updated_by) "
    "VALUES (%s, %s, %s) ON CONFLICT (inventory_type) DO NOTHING"
)


class SeedConnection(Protocol):
    """Minimal psycopg-Connection surface the seed uses (fakes drive tests)."""

    def execute(self, sql: str, params: Sequence[Any] | None = None) -> Any: ...

    def transaction(self) -> Any: ...


def seed_assignments(conn: SeedConnection) -> list[str]:
    """Seed the three assignments idempotently; return the types seeded.

    Runs in a single transaction (three DML inserts — no DDL). ``ON CONFLICT
    DO NOTHING`` makes a re-run a no-op for rows that already exist, so an
    operator's assignment change survives every re-deploy.
    """
    seeded: list[str] = []
    with conn.transaction():
        for inventory_type, system_id in (
            ("product", SEED_SYSTEM_ID),
            ("service", SEED_SYSTEM_ID),
            ("resource", None),
        ):
            conn.execute(
                _INSERT_ASSIGNMENT, (inventory_type, system_id, SEED_UPDATED_BY)
            )
            seeded.append(inventory_type)
    return seeded
