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
        "service_catalog_pattern": 8,
        "service_catalog_dry_run": 8,
        "service_catalog_rule": 1,
        "service_catalog_rule_target": 2,
        "service_catalog_archetype": 6,
        "service_catalog_archetype_variant": 1,
        "service_catalog_modifier": 8,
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
    assert len(set(seed_mod.seed_ids().values())) == 38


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


# -- Registry seed content (task 5.9; design › Seed catalogue) ------------------------

#: The six seeded archetypes: code -> (name, default ponrMilestone, modifiers).
EXPECTED_ARCHETYPES: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "shared-connectivity": (
        "Shared Connectivity",
        "Service activated",
        (
            "siteBound",
            "equipmentOwnership",
            "delivery",
            "billingModel",
            "install",
            "highAvailability",
        ),
    ),
    "dedicated-connectivity": (
        "Dedicated Connectivity",
        "Handoff complete",
        (
            "siteBound",
            "delivery",
            "buildRequired",
            "billingModel",
            "install",
            "highAvailability",
        ),
    ),
    "managed-hardware-service": (
        "Managed Hardware + Service",
        "Service activated",
        (
            "siteBound",
            "equipmentOwnership",
            "delivery",
            "buildRequired",
            "billingModel",
            "install",
            "highAvailability",
            "quantitySeat",
        ),
    ),
    "unified-communications": (
        "Unified Communications",
        "Numbers activated",
        (
            "siteBound",
            "equipmentOwnership",
            "delivery",
            "billingModel",
            "install",
            "highAvailability",
            "quantitySeat",
        ),
    ),
    "pure-service": (
        "Pure Service",
        "Service activated",
        ("billingModel", "quantitySeat", "highAvailability"),
    ),
    "professional-services": (
        "Professional Services",
        "Acceptance signed",
        ("siteBound", "billingModel", "quantitySeat"),
    ),
}

#: The eight seeded enumerated modifiers: code -> (name, allowed values).
EXPECTED_ENUMERATED_MODIFIERS: dict[str, tuple[str, tuple[str, ...]]] = {
    "siteBound": ("Site-bound", ("yes", "no")),
    "equipmentOwnership": ("Equipment ownership", ("rental", "byo", "purchase")),
    "delivery": ("Delivery", ("onNet", "offNet", "partner", "external")),
    "buildRequired": ("Build required", ("yes", "no")),
    "billingModel": (
        "Billing model",
        ("flatRecurring", "tiered", "perSeat", "usage", "oneTime", "milestone"),
    ),
    "install": ("Install", ("self", "pro", "takeover", "none")),
    "highAvailability": ("High availability", ("yes", "no")),
}

#: The seeded integer modifier: code -> (name, minimum, maximum).
EXPECTED_INTEGER_MODIFIER = ("quantitySeat", "Quantity / seat", 1, 10000)

#: The seven new published seed patterns: version -> (PONR step id, step name).
EXPECTED_SEED_PATTERNS: dict[int, tuple[str, str]] = {
    2: ("service-activated", "Service activated"),
    3: ("handoff-complete", "Handoff complete"),
    4: ("service-activated", "Service activated"),
    5: ("numbers-activated", "Numbers activated"),
    6: ("service-activated", "Service activated"),
    7: ("acceptance-signed", "Acceptance signed"),
    8: ("construction-complete", "Construction complete"),
}


def _decoded_json(row: dict[str, Any], field: str) -> Any:
    raw = row[field]
    return json.loads(raw) if isinstance(raw, str) else raw


def _ponr_steps(document: dict[str, Any]) -> list[dict[str, Any]]:
    return [step for step in document["steps"] if step.get("ponr")]


def test_seed_registry__six_active_archetypes_with_exact_names_and_codes() -> None:
    db = StoreDB()
    seed_mod.seed(db, canonicalize=fake_canonical)
    archetypes = db.tables["service_catalog_archetype"]
    assert len(archetypes) == 6
    by_code = {row["code"]: row for row in archetypes.values()}
    assert set(by_code) == set(EXPECTED_ARCHETYPES)
    patterns = db.tables["service_catalog_pattern"]
    for code, (name, milestone, modifiers) in EXPECTED_ARCHETYPES.items():
        row = by_code[code]
        assert row["name"] == name
        assert row["status"] == "'active'"
        assert row["ponr_milestone"] == milestone
        assert sorted(_decoded_json(row, "applicable_modifiers")) == sorted(modifiers)
        assert row["pattern_id"] in patterns
        assert patterns[row["pattern_id"]]["lifecycle_status"] == "'published'"


def test_seed_registry__managed_hardware_service_applies_every_modifier() -> None:
    db = StoreDB()
    seed_mod.seed(db, canonicalize=fake_canonical)
    ids = seed_mod.seed_ids()
    row = db.tables["service_catalog_archetype"][
        ids["archetype_managed_hardware_service"]
    ]
    applied = _decoded_json(row, "applicable_modifiers")
    assert len(applied) == 8
    assert sorted(applied) == sorted(EXPECTED_ARCHETYPES["managed-hardware-service"][2])
    pattern = db.tables["service_catalog_pattern"][row["pattern_id"]]
    assert pattern["lifecycle_status"] == "'published'"
    ponr = _ponr_steps(json.loads(pattern["content"]))
    assert len(ponr) == 1
    assert ponr[0]["name"] == "Service activated"
    assert ponr[0]["name"] == row["ponr_milestone"]


def test_seed_registry__managed_hardware_service_seeds_a_construction_variant() -> None:
    db = StoreDB()
    seed_mod.seed(db, canonicalize=fake_canonical)
    ids = seed_mod.seed_ids()
    archetype_id = ids["archetype_managed_hardware_service"]
    variants = [
        row
        for row in db.tables["service_catalog_archetype_variant"].values()
        if row["archetype_id"] == archetype_id
    ]
    assert len(variants) == 1
    variant = variants[0]
    assert _decoded_json(variant, "condition") == [
        {"modifier": "buildRequired", "value": "yes"}
    ]
    assert variant["ponr_milestone_override"] == "Construction complete"
    base_pattern_id = db.tables["service_catalog_archetype"][archetype_id]["pattern_id"]
    assert variant["pattern_id"] != base_pattern_id
    pattern = db.tables["service_catalog_pattern"][variant["pattern_id"]]
    assert pattern["lifecycle_status"] == "'published'"
    ponr = _ponr_steps(json.loads(pattern["content"]))
    assert len(ponr) == 1
    assert ponr[0]["id"] == "construction-complete"
    assert ponr[0]["name"] == "Construction complete"


def test_seed_registry__eight_active_modifiers_with_exact_domains() -> None:
    db = StoreDB()
    seed_mod.seed(db, canonicalize=fake_canonical)
    modifiers = db.tables["service_catalog_modifier"]
    assert len(modifiers) == 8
    by_code = {row["code"]: row for row in modifiers.values()}
    expected_codes = set(EXPECTED_ENUMERATED_MODIFIERS) | {EXPECTED_INTEGER_MODIFIER[0]}
    assert set(by_code) == expected_codes
    for code in expected_codes:
        row = by_code[code]
        assert row["status"] == "'active'"
        assert isinstance(row["name"], str) and row["name"]
        assert isinstance(row["effect"], str) and row["effect"]
    for code, (name, values) in EXPECTED_ENUMERATED_MODIFIERS.items():
        row = by_code[code]
        assert row["name"] == name
        assert row["value_type"] == "enumerated"
        assert row["minimum"] is None and row["maximum"] is None
        assert _decoded_json(row, "allowed_values") == list(values)
    code, name, minimum, maximum = EXPECTED_INTEGER_MODIFIER
    seat = by_code[code]
    assert seat["name"] == name
    assert seat["value_type"] == "integer"
    assert (seat["minimum"], seat["maximum"]) == (minimum, maximum)
    assert _decoded_json(seat, "allowed_values") == []


def test_seed_registry__seven_published_seed_patterns_with_dry_run_and_ponr() -> None:
    db = StoreDB()
    seed_mod.seed(db, canonicalize=fake_canonical)
    ids = seed_mod.seed_ids()
    patterns = db.tables["service_catalog_pattern"]
    dry_runs = db.tables["service_catalog_dry_run"]
    assert len(patterns) == 8 and len(dry_runs) == 8
    by_version = {
        row["version_number"]: row
        for row in patterns.values()
        if row["spec_id"] == ids["cfs"]
    }
    assert set(by_version) == {1, *EXPECTED_SEED_PATTERNS}
    for version, (step_id, step_name) in EXPECTED_SEED_PATTERNS.items():
        pattern = by_version[version]
        assert pattern["lifecycle_status"] == "'published'"
        assert pattern["step_count"] == 2
        document = json.loads(pattern["content"])
        assert all(step["kind"] == "callSystem" for step in document["steps"])
        ponr = _ponr_steps(document)
        assert [step["id"] for step in ponr] == [step_id]
        assert ponr[0]["name"] == step_name
        matching = [
            row
            for row in dry_runs.values()
            if row["pattern_id"] == pattern["id"]
            and row["content_sha256"] == pattern["content_sha256"]
        ]
        assert len(matching) == 1


def test_seed_registry__seed_patterns_validate_and_hash_canonically() -> None:
    from galaxy_fulfillment_dsl.canonical import canonical_document
    from galaxy_fulfillment_dsl.validate import validate

    db = StoreDB()
    seed_mod.seed(db)  # default canonicalizer
    ids = seed_mod.seed_ids()
    known = lambda system: system in {"cosmos", "oso", "nrm", "cpq"}
    by_version = {
        row["version_number"]: row
        for row in db.tables["service_catalog_pattern"].values()
        if row["spec_id"] == ids["cfs"]
    }
    for version in EXPECTED_SEED_PATTERNS:
        pattern = by_version[version]
        document = json.loads(pattern["content"])
        assert validate(document, known) == []
        assert pattern["content_sha256"] == canonical_document(document)[1]


def test_seed_registry__rerun_is_idempotent_with_no_outbox_or_audit_rows() -> None:
    db = StoreDB()
    seed_mod.seed(db, canonicalize=fake_canonical)
    first = db.snapshot()
    seed_mod.seed(db, canonicalize=fake_canonical)
    assert db.snapshot() == first
    assert {t: len(r) for t, r in first.items()} == {
        "service_catalog_spec": 3,
        "service_catalog_characteristic": 1,
        "service_catalog_pattern": 8,
        "service_catalog_dry_run": 8,
        "service_catalog_rule": 1,
        "service_catalog_rule_target": 2,
        "service_catalog_archetype": 6,
        "service_catalog_archetype_variant": 1,
        "service_catalog_modifier": 8,
    }
    sql = db.sql()
    assert not any("outbox" in statement for statement in sql)
    assert not any("audit" in statement for statement in sql)
    inserts = [s for s in sql if s.lstrip().upper().startswith("INSERT")]
    assert inserts
    assert all(s.rstrip().upper().endswith("ON CONFLICT DO NOTHING") for s in inserts)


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
