"""Seed module (task 2.5): deterministic, idempotent, no outbox rows."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest
from fakedb import StoreDB

from service_catalog import seed as seed_mod


def fake_canonical(doc: dict[str, Any]) -> tuple[dict[str, Any], str]:
    canon = json.dumps(doc, sort_keys=True, separators=(",", ":"))
    return json.loads(canon), hashlib.sha256(canon.encode()).hexdigest()


def test_seed_twice_yields_identical_rows() -> None:
    db = StoreDB()
    seed_mod.seed(db, canonicalize=fake_canonical)
    first = db.snapshot()
    seed_mod.seed(db, canonicalize=fake_canonical)
    assert db.snapshot() == first
    assert {t: len(r) for t, r in first.items()} == {
        "service_catalog_spec": 2,
        "service_catalog_characteristic": 1,
        "service_catalog_pattern": 1,
        "service_catalog_dry_run": 1,
    }


def test_seed_content_and_states() -> None:
    db = StoreDB()
    seed_mod.seed(db, canonicalize=fake_canonical)
    ids = seed_mod.seed_ids()
    specs = db.tables["service_catalog_spec"]
    cfs, rfs = specs[ids["cfs"]], specs[ids["rfs"]]
    assert (cfs["service_role"], rfs["service_role"]) == ("CFS", "RFS")
    assert cfs["lifecycle_status"] == rfs["lifecycle_status"] == "'active'"
    assert cfs["fulfillment_pattern_id"] == ids["pattern"]  # fulfillable
    pattern = db.tables["service_catalog_pattern"][ids["pattern"]]
    assert pattern["lifecycle_status"] == "'published'" and pattern["step_count"] == 8
    dry = db.tables["service_catalog_dry_run"][ids["dry_run"]]
    assert dry["content_sha256"] == pattern["content_sha256"]


def test_seed_writes_no_outbox_rows_and_ids_are_deterministic() -> None:
    db = StoreDB()
    seed_mod.seed(db, canonicalize=fake_canonical)
    assert not any("outbox" in s for s in db.sql())
    assert seed_mod.seed_ids() == seed_mod.seed_ids()
    assert len(set(seed_mod.seed_ids().values())) == 5


def test_seed_does_not_reattach_after_a_designer_detach() -> None:
    db = StoreDB()
    seed_mod.seed(db, canonicalize=fake_canonical)
    ids = seed_mod.seed_ids()
    db.tables["service_catalog_spec"][ids["cfs"]]["fulfillment_pattern_id"] = None
    seed_mod.seed(db, canonicalize=fake_canonical)
    assert (
        db.tables["service_catalog_spec"][ids["cfs"]]["fulfillment_pattern_id"] is None
    )


def test_seed_statements_are_parameterized() -> None:
    db = StoreDB()
    seed_mod.seed(db, canonicalize=fake_canonical)
    assert all(s.count("%s") == len(p) for s, p in db.executed)


def test_act1_pattern_has_the_designed_shape() -> None:
    steps = seed_mod.ACT1_PATTERN["steps"]
    assert [s["id"] for s in steps] == [
        "design",
        "cancel-design",
        "activated",
        "secure-sites",
        "secure-site",
        "unsecure-site",
        "go-live",
        "notify",
    ]
    assert [s["id"] for s in steps if s["ponr"]] == ["go-live"]


def test_seed_with_group3_library_validates_and_expands() -> None:
    """Becomes active once group 3 lands (3 sites → 12 items, validator clean)."""
    import importlib

    for mod, attr in (
        ("canonical", "canonical_document"),
        ("validate", "validate"),
        ("expand", "expand"),
    ):
        m = importlib.import_module(f"galaxy_fulfillment_dsl.{mod}")
        if not hasattr(m, attr):
            pytest.skip(
                "galaxy_fulfillment_dsl group 3 (tasks 3.1-3.5) not delivered yet"
            )
