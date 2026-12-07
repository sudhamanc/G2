"""Unit tests for the party simulator store (task 7.1).

The item shapes, the seed get-or-create idempotency, the reset semantics and
the demo-key alignment (the seeded customer external ids match the
identity-access demo customer keys ``customer-a``/``customer-b`` — D7/ADR-0011).
"""

from __future__ import annotations

from typing import Any

from party_simulator import seed
from party_simulator.store import PartySimulatorStore


def test_seed_demo_keys_aligned_with_identity_access(
    store: PartySimulatorStore,
) -> None:
    """The seeded customers' external ids are aligned with the identity-access
    demo customer keys (customer-a, customer-b)."""
    seed.seed_all(store)
    customers = store.list_records("customers")
    external_ids = {record["externalId"] for record in customers}
    assert "customer-a" in external_ids
    assert "customer-b" in external_ids


def test_seed_get_or_create_is_idempotent(store: PartySimulatorStore) -> None:
    """Seeding twice does not duplicate records or overwrite the config."""
    seed.seed_all(store)
    first_count = store.count_records()
    first_config = store.get_config()

    seed.seed_all(store)  # second seed
    assert store.count_records() == first_count
    assert store.get_config() == first_config


def test_seed_creates_config_and_snapshots(store: PartySimulatorStore) -> None:
    seed.seed_all(store)
    config = store.get_config()
    assert config is not None
    assert config["scenario"] == "happy"
    # The seed snapshots exist (the stale-data serve-seed source).
    assert store.get_seed_snapshot("customers")
    assert store.get_seed_snapshot("partyRoles")
    assert store.get_seed_snapshot("billingAccounts")


def test_seed_snapshot_is_never_mutated(store: PartySimulatorStore) -> None:
    """The seed snapshots are never mutated (the stale-data source)."""
    seed.seed_all(store)
    snapshot_before = store.get_seed_snapshot("customers")
    # Rename a live customer.
    live = store.list_records("customers")[0]
    live["name"] = "Renamed Corp"
    store.put_record("customers", live)
    # The snapshot is unchanged.
    assert store.get_seed_snapshot("customers") == snapshot_before


def test_live_record_roundtrip(store: PartySimulatorStore) -> None:
    store.put_record(
        "customers",
        {"id": "c-1", "externalId": "ext-1", "name": "Test Corp"},
    )
    record = store.get_record("customers", "c-1")
    assert record is not None
    assert record["externalId"] == "ext-1"
    assert record["name"] == "Test Corp"
    # The storage keys are present but the record fields survive.
    assert record["entity"] == "CUSTOMER"


def test_put_record_preserves_created_at_on_update(store: PartySimulatorStore) -> None:
    store.put_record("customers", {"id": "c-1", "externalId": "ext-1", "name": "A"})
    created = store.get_record("customers", "c-1")["created_at"]
    store.put_record("customers", {"id": "c-1", "externalId": "ext-1", "name": "B"})
    updated = store.get_record("customers", "c-1")
    assert updated["created_at"] == created  # GSI sort key stable
    assert updated["name"] == "B"


def test_reset_deletes_and_reseeds(store: PartySimulatorStore) -> None:
    seed.seed_all(store)
    # 2 customers + 1 party role + 1 billing account = 4 live records.
    assert store.count_records() == 4
    # Add an extra live customer record (as a create would).
    store.put_record("customers", {"id": "extra", "externalId": "ext-x", "name": "X"})
    assert store.count_records() == 5

    cleared = store.delete_all_records()
    assert cleared == 5
    assert store.count_records() == 0

    # Re-seed (reset semantics): the seed snapshots + live records + config.
    store.put_seed_snapshot_if_absent("customers", seed.SEED_RECORDS["customers"])
    seeded = seed.seed_all(store, force=True)
    assert seeded["customers"] == 2
    assert store.count_records() == 4


def test_config_partial_update(store: PartySimulatorStore) -> None:
    store.put_config_if_absent(seed.DEFAULT_CONFIG)
    store.put_config({"scenario": "down"})
    config = store.get_config()
    assert config is not None
    assert config["scenario"] == "down"
    # The other fields are retained.
    assert config["seed"] == "party-demo-seed"


def test_config_null_field_is_removed(store: PartySimulatorStore) -> None:
    store.put_config_if_absent({**seed.DEFAULT_CONFIG, "latencyMs": 500})
    store.put_config({"latencyMs": None})
    config = store.get_config()
    assert config is not None
    assert "latencyMs" not in config  # DynamoDB has no null type


def test_put_config_if_absent_does_not_overwrite(store: PartySimulatorStore) -> None:
    store.put_config_if_absent({"scenario": "happy", "seed": "original"})
    created = store.put_config_if_absent({"scenario": "down", "seed": "new"})
    assert created is False
    config = store.get_config()
    assert config is not None
    assert config["scenario"] == "happy"  # the original is retained


# --------------------------------------------------------------------------
# The seed CFN wrapper (m-0327 point 1 — the stack's seed custom resource
# invokes party_simulator.seed.lambda_handler)
# --------------------------------------------------------------------------


def test_seed_lambda_handler_create_seeds(
    store: PartySimulatorStore, monkeypatch: Any
) -> None:
    from party_simulator import seed as seed_module

    monkeypatch.setenv("PARTY_STATE_TABLE_NAME", "party-simulator-state-test")
    # Point the store factory at the moto-backed table.
    monkeypatch.setattr(seed_module, "PartySimulatorStore", lambda name: store)
    result = seed_module.lambda_handler(
        {"RequestType": "Create", "PhysicalResourceId": None}, None
    )
    assert result["PhysicalResourceId"] == seed_module.SEED_PHYSICAL_RESOURCE_ID
    assert result["Data"]["customersSeeded"] == 2
    assert store.count_records() == 4


def test_seed_lambda_handler_delete_is_noop(
    store: PartySimulatorStore, monkeypatch: Any
) -> None:
    from party_simulator import seed as seed_module

    monkeypatch.setenv("PARTY_STATE_TABLE_NAME", "party-simulator-state-test")
    result = seed_module.lambda_handler(
        {"RequestType": "Delete", "PhysicalResourceId": "party-simulator-seed"}, None
    )
    assert result == {"PhysicalResourceId": "party-simulator-seed"}
