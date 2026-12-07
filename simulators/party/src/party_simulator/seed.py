"""The seeded demo records and the default run configuration (design §8 —
task 7.1).

Get-or-create by ``pk`` — an existing item is **never overwritten**, so a
redeploy (or a ``POST /_sim/party/seed``) cannot wipe an operator's
configuration or clear live records (reset is the explicit clear).

The seeded customers' external ids are **aligned with the identity-access demo
customer keys** (``customer-a``, ``customer-b`` — D7/ADR-0011) so the delivered
PM→customer-A assignment scopes party-account's data with **no code change** to
identity-access. The seed snapshots are never mutated (the ``stale-data``
serve-seed source).
"""

from __future__ import annotations

from typing import Any

from party_simulator.store import PartySimulatorStore

__all__ = ["DEFAULT_CONFIG", "SEED_RECORDS", "seed_all"]

#: The default run configuration (contract › SimulatorConfig).
DEFAULT_CONFIG: dict[str, Any] = {
    "scenario": "happy",
    "latencyMs": None,
    "failureRate": None,
    "seed": "party-demo-seed",
}

#: The seeded demo records (design §8). The customers' external ids are aligned
#: with the identity-access demo customer keys (``customer-a``, ``customer-b``).
SEED_RECORDS: dict[str, list[dict[str, Any]]] = {
    "customers": [
        {
            "id": "sim-cust-1",
            "externalId": "customer-a",
            "name": "Acme Enterprises",
            "description": "Enterprise customer — demo seed",
            "status": "active",
        },
        {
            "id": "sim-cust-2",
            "externalId": "customer-b",
            "name": "Globex Corporation",
            "description": "Enterprise customer — demo seed",
            "status": "active",
        },
    ],
    "partyRoles": [
        {
            "id": "sim-role-1",
            "externalId": "ext-party-3",
            "name": "Site Contact — Acme HQ",
            "role": "siteContact",
            "customerExternalId": "customer-a",
            "characteristics": {"email": "site-contact@acme.example"},
        },
    ],
    "billingAccounts": [
        {
            "id": "sim-ba-1",
            "externalId": "ba-77",
            "name": "Acme Enterprises — Billing",
            "customerExternalId": "customer-a",
            "accountType": "billing",
            "state": "active",
        },
    ],
}


def seed_all(store: PartySimulatorStore, *, force: bool = False) -> dict[str, int]:
    """(Re)create the seed snapshots, the live records and the default config.

    Get-or-create unless ``force`` (reset): the snapshots and the default config
    are created **if absent**; the live records are (re)created from the seed.
    Returns the per-kind seeded counts.
    """
    seeded: dict[str, int] = {}
    for kind, records in SEED_RECORDS.items():
        if force:
            # Reset: re-create the live records from the seed (the snapshot is
            # restored separately by the caller).
            for record in records:
                store.put_record(kind, record)
        else:
            store.put_seed_snapshot_if_absent(kind, records)
            # Seed the live records too (get-or-create per record).
            for record in records:
                if store.get_record(kind, str(record["id"])) is None:
                    store.put_record(kind, record)
        seeded[kind] = len(records)
    if force:
        store.restore_config(DEFAULT_CONFIG)
    else:
        store.put_config_if_absent(DEFAULT_CONFIG)
    return seeded
