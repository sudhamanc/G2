"""Seed module (task 2.5): deterministic, idempotent, no outbox rows."""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Sequence
from typing import Any

import pytest
from service_catalog_fakedb import Result, StoreDB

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
        "service_catalog_spec": 3,
        "service_catalog_characteristic": 1,
        "service_catalog_pattern": 1,
        "service_catalog_dry_run": 1,
        "service_catalog_rule": 1,
        "service_catalog_rule_target": 2,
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
    assert len(set(seed_mod.seed_ids().values())) == 9


def test_seed_fixtures_expired_spec_and_active_rule_target() -> None:
    """Task 4.2: expired active spec + active rule targeting it (sweep guard)."""
    db = StoreDB()
    seed_mod.seed(db, canonicalize=fake_canonical)
    ids = seed_mod.seed_ids()
    expired = db.tables["service_catalog_spec"][ids["expired_spec"]]
    assert expired["lifecycle_status"] == "'active'"
    assert expired["valid_to"] == seed_mod.EXPIRED_VALID_TO
    rule = db.tables["service_catalog_rule"][ids["rule"]]
    assert rule["lifecycle_status"] == "'active'" and rule["environment"] == "'dev'"
    targets = db.tables["service_catalog_rule_target"]
    assert {
        targets[ids["rule_target_cfs"]]["spec_id"],
        targets[ids["rule_target_expired"]]["spec_id"],
    } == {
        ids["cfs"],
        ids["expired_spec"],
    }
    # The active rule targets the expired spec → the sweep reference-guard fixture.
    assert targets[ids["rule_target_expired"]]["rule_id"] == ids["rule"]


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


def test_seeded_pattern_validates_and_expands_to_twelve_items() -> None:
    from galaxy_fulfillment_dsl.expand import Sample, expand
    from galaxy_fulfillment_dsl.validate import validate

    document = copy.deepcopy(seed_mod.ACT1_PATTERN)
    assert validate(document, lambda s: s in {"cosmos", "oso", "nrm", "cpq"}) == []
    assert expand(document, Sample.of(["A", "B", "C"])).item_count == 12


def test_seed_with_the_real_canonicalizer_stores_the_canonical_hash() -> None:
    from galaxy_fulfillment_dsl.canonical import canonical_document

    db = StoreDB()
    seed_mod.seed(db)  # default canonicalizer
    ids = seed_mod.seed_ids()
    pattern = db.tables["service_catalog_pattern"][ids["pattern"]]
    assert pattern["content_sha256"] == canonical_document(seed_mod.ACT1_PATTERN)[1]
    assert (
        json.loads(pattern["content"])["steps"][0]["id"] == "activated"
    )  # canonical order


# -- CloudFormation Provider onEvent handler ------------------------------------------


class _Conn(StoreDB):
    autocommit = False


def _patch_connect(monkeypatch: pytest.MonkeyPatch, conn: StoreDB) -> None:
    monkeypatch.setattr(seed_mod, "_connect", lambda: conn)


def test_handler_create_seeds_in_one_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _Conn()
    _patch_connect(monkeypatch, conn)
    out = seed_mod.lambda_handler({"RequestType": "Create"}, None)
    assert out["PhysicalResourceId"] == "service-catalog-content-seed"
    assert out["Data"] == {"status": "seeded"}
    assert len(conn.tables["service_catalog_spec"]) == 3
    assert conn.committed and not conn.rolled_back


def test_handler_update_is_idempotent_and_keeps_physical_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _Conn()
    _patch_connect(monkeypatch, conn)
    seed_mod.lambda_handler({"RequestType": "Create"}, None)
    first = conn.snapshot()
    out = seed_mod.lambda_handler(
        {"RequestType": "Update", "PhysicalResourceId": "pid-1"}, None
    )
    assert out["PhysicalResourceId"] == "pid-1" and conn.snapshot() == first


def test_handler_delete_is_a_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> object:
        raise AssertionError("Delete must not connect")

    monkeypatch.setattr(seed_mod, "_connect", boom)
    out = seed_mod.lambda_handler(
        {"RequestType": "Delete", "PhysicalResourceId": "pid-9"}, None
    )
    assert out == {"PhysicalResourceId": "pid-9"}


def test_handler_failure_is_generic_and_rolls_back(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:

    class Failing(_Conn):
        def execute(self, sql: str, params: Sequence[Any] | None = None) -> Result:
            raise RuntimeError("internal detail: db-host-123")

    conn = Failing()
    _patch_connect(monkeypatch, conn)
    with pytest.raises(RuntimeError) as ei:
        seed_mod.lambda_handler({"RequestType": "Create"}, None)
    assert "db-host-123" not in str(ei.value) and ei.value.__cause__ is None
    assert "db-host-123" in caplog.text  # full detail only in CloudWatch logs
    assert conn.committed == []


def test_connect_uses_admin_dsql_settings_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    import types

    calls: dict[str, object] = {}

    class FakeConn:
        autocommit = False

    def fake_connect(**kw: object) -> FakeConn:
        calls.update(kw)
        return FakeConn()

    module = types.ModuleType("aurora_dsql_psycopg")
    module.connect = fake_connect  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "aurora_dsql_psycopg", module)
    monkeypatch.setenv("GALAXY_DSQL_HOST", "cluster.example")
    monkeypatch.delenv("GALAXY_DSQL_REGION", raising=False)
    monkeypatch.delenv("GALAXY_DSQL_USER", raising=False)
    conn = seed_mod._connect()
    assert calls == {"host": "cluster.example", "region": "us-east-2", "user": "admin"}
    assert conn.autocommit is True
