"""Unit tests for the shipped default rule set seed (task 1.2).

Covers the verify line: the seed is idempotent (a second run is a no-op), an
edit to a seeded row survives re-seed, and the seeded rows carry the design's
default rule set (five routing rules including the site-count rule with
threshold 10; two contracted-value validation rules). The rule *collection*
read returning the defaults is exercised in ``test_intake_rules.py``.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from conftest import FakeDSQL  # noqa: F401  (fixture type)

from product_ordering import seed


@pytest.fixture
def conn() -> FakeDSQL:
    return FakeDSQL()


def _routing_rows(conn: FakeDSQL) -> list[dict[str, Any]]:
    return list(conn.tables.get("intake_routing_rule", []))


def _validation_rows(conn: FakeDSQL) -> list[dict[str, Any]]:
    return list(conn.tables.get("contracted_value_validation_rule", []))


def test_seed_inserts_the_default_rule_set(conn: FakeDSQL) -> None:
    seed.seed(conn)
    routing = _routing_rows(conn)
    validation = _validation_rows(conn)
    assert len(routing) == 5
    assert len(validation) == 2
    names = {row["name"] for row in routing}
    assert names == {
        "Custom product requires the agreement path",
        "Custom SOW requires the agreement path",
        "Build-required dedicated connectivity requires the agreement path",
        "Staggered/customer-driven site dates require the agreement path",
        "More than ten sites requires the agreement path",
    }
    for row in routing:
        assert row["target_path"] == "agreement"
        assert row["condition_version"] == "1.0"
        assert row["seeded"] is True
        assert row["enabled"] is True
        assert row["created_by"] == "seed"
    for row in validation:
        assert row["seeded"] is True
        assert row["enabled"] is True


def test_site_count_rule_carries_threshold_ten(conn: FakeDSQL) -> None:
    seed.seed(conn)
    site_count = next(
        row
        for row in _routing_rows(conn)
        if row["name"] == "More than ten sites requires the agreement path"
    )
    assert site_count["condition"] == [{"field": "siteCount", "op": "gt", "value": 10}]


def test_seed_is_idempotent_second_run_is_a_noop(conn: FakeDSQL) -> None:
    seed.seed(conn)
    before_routing = [dict(row) for row in _routing_rows(conn)]
    before_validation = [dict(row) for row in _validation_rows(conn)]
    seed.seed(conn)
    assert _routing_rows(conn) == before_routing
    assert _validation_rows(conn) == before_validation


def test_edit_to_a_seeded_row_survives_re_seed(conn: FakeDSQL) -> None:
    """Re-seeding never clobbers a product-ops edit (D8): the row exists →
    the insert is a no-op."""
    seed.seed(conn)
    site_count_id = next(
        row["id"]
        for row in _routing_rows(conn)
        if row["name"] == "More than ten sites requires the agreement path"
    )
    # Product ops re-threshold the rule to 20 and disable another rule.
    conn.execute(
        "UPDATE intake_routing_rule SET condition = %s, updated_at = now() "
        "WHERE id = %s",
        (json.dumps([{"field": "siteCount", "op": "gt", "value": 20}]), site_count_id),
    )
    conn.execute(
        "UPDATE intake_routing_rule SET enabled = %s, updated_at = now() "
        "WHERE id = %s",
        (False, site_count_id),
    )
    seed.seed(conn)
    edited = next(row for row in _routing_rows(conn) if row["id"] == site_count_id)
    assert edited["condition"] == [
        {"field": "siteCount", "op": "gt", "value": 20}
    ]
    assert edited["enabled"] is False
    assert len(_routing_rows(conn)) == 5


def test_seed_ids_are_deterministic_uuidv5() -> None:
    first = seed.seed_ids()
    second = seed.seed_ids()
    assert first == second
    import uuid

    for value in first.values():
        parsed = uuid.UUID(value)
        assert parsed.version == 5


def test_lambda_handler_create_seeds_and_delete_is_a_noop(
    conn: FakeDSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(seed, "_connect", lambda: conn)
    result = seed.lambda_handler(
        {"RequestType": "Create", "PhysicalResourceId": ""}, None
    )
    assert result["PhysicalResourceId"] == "product-ordering-intake-rules-seed"
    assert result["Data"]["status"] == "seeded"
    assert len(_routing_rows(conn)) == 5

    delete = seed.lambda_handler({"RequestType": "Delete"}, None)
    assert delete["PhysicalResourceId"] == "product-ordering-intake-rules-seed"
    # Delete does not remove the rows (they go with the cluster).
    assert len(_routing_rows(conn)) == 5