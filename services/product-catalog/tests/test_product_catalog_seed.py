"""Unit tests for the demo product-specification seed (deploy-2).

The agreement-path catalog-validation seed: a deterministic active v1 product
specification the CPQ agreement templates + demo agreements reference. Covers
the ContentSeed pattern's guarantees — deterministic id, idempotent re-run,
active v1 + the templates' characteristics — and the CFN handler shape.
"""

from __future__ import annotations

from typing import Any

import pytest
from product_catalog_fakedb import FakeDSQL

from product_catalog import seed, seed_declarations


@pytest.fixture
def conn() -> FakeDSQL:
    return FakeDSQL()


def _spec_rows(conn: FakeDSQL) -> list[dict[str, Any]]:
    return list(conn.tables.get("product_specification", []))


def _char_rows(conn: FakeDSQL) -> list[dict[str, Any]]:
    return list(conn.tables.get("product_characteristic", []))


def test_seed_creates_active_v1_spec_with_the_template_characteristics(
    conn: FakeDSQL,
) -> None:
    seed.seed(conn)
    specs = {row["id"]: row for row in _spec_rows(conn)}
    assert len(specs) == 5  # agreement-demo + lifecycle-demo + 3 effective-dates
    spec = specs[seed.DEMO_PRODUCT_SPEC_ID]
    assert spec["lifecycle_status"] == "active"
    assert spec["version_number"] == 1
    assert spec["family_key"] == "agreement-demo-bundle"

    chars = {
        row["id"]: row
        for row in _char_rows(conn)
        if row["specification_id"] == seed.DEMO_PRODUCT_SPEC_ID
    }
    assert len(chars) == 2
    bandwidth = chars[seed.seed_ids()["char_bandwidth"]]
    assert bandwidth["name"] == "bandwidthMbps"
    assert bandwidth["value_type"] == "integer"
    assert bandwidth["value_constraints"] == {"minValue": 10, "maxValue": 1000}
    assert bandwidth["required"] is True
    ott = chars[seed.seed_ids()["char_ott"]]
    assert ott["name"] == "ottSecurity"
    assert ott["value_type"] == "boolean"


def test_seed_is_idempotent_second_run_is_a_noop(conn: FakeDSQL) -> None:
    seed.seed(conn)
    before_specs = [dict(row) for row in _spec_rows(conn)]
    before_chars = [dict(row) for row in _char_rows(conn)]
    seed.seed(conn)
    assert _spec_rows(conn) == before_specs
    assert _char_rows(conn) == before_chars


def test_deterministic_id_is_the_documented_uuid() -> None:
    """The id is the ContentSeed UUIDv5 derivation — and the one
    ``simulators/cpq`` references as AGREEMENT_DEMO_PRODUCT_SPEC_ID."""
    assert seed.DEMO_PRODUCT_SPEC_ID == "2649e528-4c24-5fdf-a6b7-995c8d204650"
    assert seed.seed_ids()["spec"] == seed.DEMO_PRODUCT_SPEC_ID


# ---------------------------------------------------------------------------
# The lifecycle-demo spec (allow-retired-versions-for-lifecycle-orders §6.1)
# ---------------------------------------------------------------------------


def test_lifecycle_demo_spec_is_seeded_active_v1_with_the_exact_id(
    conn: FakeDSQL,
) -> None:
    """The lifecycle-demo spec carries the deterministic id the CPQ
    ``retired-*`` templates and the contract's ``retiredNewSalesVersion``
    example cite — ``ee2ff0aa-fe4d-5c52-a316-25bac14436df`` — seeded
    **active** v1 (the demo/smoke retires it through the delivered TMF620
    transition, never seeded retired)."""
    seed.seed(conn)
    spec = next(
        row
        for row in _spec_rows(conn)
        if row["id"] == seed.LIFECYCLE_DEMO_PRODUCT_SPEC_ID
    )
    assert seed.LIFECYCLE_DEMO_PRODUCT_SPEC_ID == (
        "ee2ff0aa-fe4d-5c52-a316-25bac14436df"
    )
    assert spec["lifecycle_status"] == "active"
    assert spec["version_number"] == 1
    assert spec["family_key"] == "lifecycle-demo-dia"
    assert spec["family_name"] == "Lifecycle Demo DIA"
    assert spec["name"] == "Enterprise DIA circuit (legacy)"
    # The deterministic derivation is recorded in both modules.
    assert seed.seed_ids()["lifecycle_spec"] == seed.LIFECYCLE_DEMO_PRODUCT_SPEC_ID


def test_lifecycle_demo_spec_has_one_required_bandwidth_characteristic(
    conn: FakeDSQL,
) -> None:
    """One required integer ``bandwidthMbps`` (cardinality 1..1) with the
    agreement-demo constraint shape (min 10, max 1000) — the constraint the
    spec scenario "value 5000 rejected" maps onto."""
    seed.seed(conn)
    char = next(
        row
        for row in _char_rows(conn)
        if row["id"] == seed.seed_ids()["lifecycle_char_bandwidth"]
    )
    assert char["name"] == "bandwidthMbps"
    assert char["specification_id"] == seed.LIFECYCLE_DEMO_PRODUCT_SPEC_ID
    assert char["value_type"] == "integer"
    assert char["required"] is True
    assert char["min_cardinality"] == 1
    assert char["max_cardinality"] == 1
    assert char["value_constraints"] == {"minValue": 10, "maxValue": 1000}


def test_second_seed_run_adds_nothing(conn: FakeDSQL) -> None:
    """The lifecycle-demo seed re-runs idempotently — a second run is a no-op
    for both specs (the existing idempotency test covers row equality)."""
    seed.seed(conn)
    before = ([dict(r) for r in _spec_rows(conn)], [dict(r) for r in _char_rows(conn)])
    seed.seed(conn)
    after = ([dict(r) for r in _spec_rows(conn)], [dict(r) for r in _char_rows(conn)])
    assert before == after
    assert len(after[0]) == 5
    assert len(after[1]) == 3


def test_edit_to_the_seeded_spec_survives_re_seed(conn: FakeDSQL) -> None:
    """Re-seeding never clobbers an edit (the row exists → ON CONFLICT no-op)."""
    seed.seed(conn)
    conn.execute(
        "UPDATE product_specification SET lifecycle_status = %s WHERE id = %s",
        ("retired", seed.DEMO_PRODUCT_SPEC_ID),
    )
    seed.seed(conn)
    spec = next(
        row for row in _spec_rows(conn) if row["id"] == seed.DEMO_PRODUCT_SPEC_ID
    )
    assert spec["lifecycle_status"] == "retired"
    assert len(_spec_rows(conn)) == 5  # all seeded specs, unchanged


def test_lambda_handler_create_seeds_and_delete_is_a_noop(
    conn: FakeDSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(seed, "_connect", lambda: conn)
    result = seed.lambda_handler(
        {"RequestType": "Create", "PhysicalResourceId": ""}, None
    )
    assert result["PhysicalResourceId"] == "product-catalog-demo-seed"
    assert result["Data"]["status"] == "seeded"
    assert result["Data"]["specId"] == seed.DEMO_PRODUCT_SPEC_ID
    assert len(_spec_rows(conn)) == 5  # agreement + lifecycle + 3 effective-dates

    delete = seed.lambda_handler({"RequestType": "Delete"}, None)
    assert delete["PhysicalResourceId"] == "product-catalog-demo-seed"
    # Delete does not remove the rows (they go with the cluster).
    assert len(_spec_rows(conn)) == 5


# ---------------------------------------------------------------------------
# The effective-dates/promotion demo fixtures (task 4.1)
# ---------------------------------------------------------------------------


def test_effective_dates_demo_fixtures_are_seeded(
    conn: FakeDSQL,
) -> None:
    """The #21 fixtures: a ``dev`` family with v1 ``active`` + ``valid_to`` past
    (the sweep target), v2 ``draft`` + future ``valid_from`` (the gate), and a
    ``test`` predecessor ``active`` version (the apply/rollback pair)."""
    from datetime import UTC, datetime

    seed.seed(conn)
    specs = {row["id"]: row for row in _spec_rows(conn)}
    ids = seed.seed_ids()

    v1 = specs[ids["edev_v1"]]
    assert v1["lifecycle_status"] == "active"
    assert v1["environment"] == "dev"
    assert v1["version_number"] == 1
    # valid_to is in the past (the sweep target).
    assert v1["valid_to"] is not None
    assert v1["valid_to"] < datetime.now(UTC)

    v2 = specs[ids["edev_v2"]]
    assert v2["lifecycle_status"] == "draft"
    assert v2["environment"] == "dev"
    assert v2["version_number"] == 2
    # valid_from is in the future (the activation gate).
    assert v2["valid_from"] is not None
    assert v2["valid_from"] > datetime.now(UTC)

    test_v1 = specs[ids["etest_v1"]]
    assert test_v1["lifecycle_status"] == "active"
    assert test_v1["environment"] == "test"
    assert test_v1["family_key"] == seed.EFFECTIVE_DATES_DEMO_FAMILY_KEY


# ---------------------------------------------------------------------------
# Seed declarations (add-archetype-registry task 6.4 — BREAKING declaration)
# ---------------------------------------------------------------------------


def test_agreement_demo_spec_seeded_with_its_exact_declaration(
    conn: FakeDSQL,
) -> None:
    """``agreement-demo-bundle`` declares archetype ``managed-hardware-service``
    with all eight modifier declarations (design › Seed catalogue ›
    Product-catalog seed declarations)."""
    seed.seed(conn)
    spec = next(
        row for row in _spec_rows(conn) if row["id"] == seed.DEMO_PRODUCT_SPEC_ID
    )
    assert spec["archetype_code"] == "managed-hardware-service"
    assert (
        spec["modifiers"] == seed_declarations.AGREEMENT_DEMO_DECLARATION["modifiers"]
    )
    assert len(spec["modifiers"]) == 8


def test_lifecycle_demo_spec_seeded_with_its_exact_declaration(
    conn: FakeDSQL,
) -> None:
    """``lifecycle-demo-connectivity`` declares archetype
    ``dedicated-connectivity`` with its six applicable modifier declarations."""
    seed.seed(conn)
    spec = next(
        row
        for row in _spec_rows(conn)
        if row["id"] == seed.LIFECYCLE_DEMO_PRODUCT_SPEC_ID
    )
    assert spec["archetype_code"] == "dedicated-connectivity"
    assert (
        spec["modifiers"] == seed_declarations.LIFECYCLE_DEMO_DECLARATION["modifiers"]
    )
    assert len(spec["modifiers"]) == 6


def test_effective_dates_demo_versions_seeded_with_their_exact_declaration(
    conn: FakeDSQL,
) -> None:
    """The ``Effective Dates Demo`` seed versions (``dev`` v1/v2 and ``test``
    v1) each declare archetype ``pure-service`` with its three applicable
    modifier declarations."""
    seed.seed(conn)
    ids = seed.seed_ids()
    specs = {row["id"]: row for row in _spec_rows(conn)}
    expected = seed_declarations.EFFECTIVE_DATES_DEMO_DECLARATION
    for key in ("edev_v1", "edev_v2", "etest_v1"):
        spec = specs[ids[key]]
        assert spec["archetype_code"] == "pure-service"
        assert spec["modifiers"] == expected["modifiers"]
        assert len(spec["modifiers"]) == 3


def test_reseed_keeps_the_seeded_declarations_unchanged(
    conn: FakeDSQL,
) -> None:
    """A re-seed is a no-op: every seeded version keeps its exact declaration."""
    seed.seed(conn)
    before = {
        row["id"]: (row["archetype_code"], row["modifiers"]) for row in _spec_rows(conn)
    }
    seed.seed(conn)
    after = {
        row["id"]: (row["archetype_code"], row["modifiers"]) for row in _spec_rows(conn)
    }
    assert before == after
    assert all(archetype for archetype, _ in after.values())


def test_seed_writes_no_outbox_or_audit_rows_and_makes_no_registry_call(
    conn: FakeDSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seeding is local and side-effect free: no outbox or audit rows, and the
    registry client seam is never touched (design D9)."""
    from product_catalog import deps

    def _forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("seed must not call the registry")

    monkeypatch.setattr(deps, "get_service_catalog_client", _forbidden)
    seed.seed(conn)
    assert not conn.tables.get("product_catalog_outbox")
    assert not conn.tables.get("product_catalog_audit_record")
    assert set(conn.tables) <= {"product_specification", "product_characteristic"}
