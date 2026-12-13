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

from product_catalog import seed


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
    specs = _spec_rows(conn)
    assert len(specs) == 1
    spec = specs[0]
    assert spec["id"] == seed.DEMO_PRODUCT_SPEC_ID
    assert spec["lifecycle_status"] == "active"
    assert spec["version_number"] == 1
    assert spec["family_key"] == "agreement-demo-bundle"

    chars = {row["name"]: row for row in _char_rows(conn)}
    assert len(chars) == 2
    bandwidth = chars["bandwidthMbps"]
    assert bandwidth["value_type"] == "integer"
    assert bandwidth["value_constraints"] == {"minValue": 10, "maxValue": 1000}
    assert bandwidth["required"] is True
    ott = chars["ottSecurity"]
    assert ott["value_type"] == "boolean"
    # Both characteristics hang off the seeded spec.
    assert all(
        row["specification_id"] == seed.DEMO_PRODUCT_SPEC_ID for row in chars.values()
    )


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


def test_edit_to_the_seeded_spec_survives_re_seed(conn: FakeDSQL) -> None:
    """Re-seeding never clobbers an edit (the row exists → ON CONFLICT no-op)."""
    seed.seed(conn)
    conn.execute(
        "UPDATE product_specification SET lifecycle_status = %s WHERE id = %s",
        ("retired", seed.DEMO_PRODUCT_SPEC_ID),
    )
    seed.seed(conn)
    spec = _spec_rows(conn)[0]
    assert spec["lifecycle_status"] == "retired"
    assert len(_spec_rows(conn)) == 1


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
    assert len(_spec_rows(conn)) == 1

    delete = seed.lambda_handler({"RequestType": "Delete"}, None)
    assert delete["PhysicalResourceId"] == "product-catalog-demo-seed"
    # Delete does not remove the rows (they go with the cluster).
    assert len(_spec_rows(conn)) == 1
