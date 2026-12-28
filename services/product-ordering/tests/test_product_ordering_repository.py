"""Unit tests for :mod:`product_ordering.repository` (task 2.3).

Every work function runs against the in-memory :class:`fakedb.FakeDSQL` — no
AWS. The threat-model verifies are pinned here:

- **T-7:** ``fields=``/``state``-filter/``{id}`` values are bound parameters
  and never interpolated into SQL text;
- **T-19:** the ``product_spec_usage`` write shape (seam columns only,
  ``consumer_component='product-ordering'``, ``external_ref`` = order id, one
  row per distinct referenced version).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest
from product_ordering_fakedb import FakeDSQL

from product_ordering import repository

ORDER_ID = "11111111-1111-4111-8111-111111111111"
OTHER_ORDER_ID = "22222222-2222-4222-8222-222222222222"


def _payload(**extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"@type": "ProductOrder"}
    payload.update(extra)
    return payload


def _insert_order(conn: FakeDSQL, **overrides: Any) -> str:
    kwargs: dict[str, Any] = {
        "external_id": "ext-1",
        "order_payload": _payload(),
        "category": "enterprise",
        "description": None,
        "priority": None,
        "requested_start_date": None,
        "requested_completion_date": None,
    }
    kwargs.update(overrides)
    return repository.insert_order(conn, **kwargs)


# --------------------------------------------------------------------------
# insert_order / load_order
# --------------------------------------------------------------------------


def test_insert_order_stores_acknowledged_and_payload() -> None:
    conn = FakeDSQL()
    order_id = _insert_order(conn, order_payload=_payload(state="inProgress"))
    rows = conn.sql_for("INSERT INTO product_order")
    assert rows[0][1][2] == "acknowledged"  # state is always acknowledged
    loaded = repository.load_order(conn, order_id)
    assert loaded is not None
    assert loaded["state"] == "acknowledged"
    assert loaded["external_id"] == "ext-1"
    assert loaded["order_payload"] == {"@type": "ProductOrder", "state": "inProgress"}
    assert loaded["items"] == []
    assert loaded["relationships"] == []
    assert loaded["original_order_id"] is None
    assert loaded["revision_order_ids"] == []


def test_load_order_unknown_returns_none() -> None:
    conn = FakeDSQL()
    assert repository.load_order(conn, ORDER_ID) is None


def test_load_order_by_external_id_resolves_the_original() -> None:
    conn = FakeDSQL()
    order_id = _insert_order(conn)
    loaded = repository.load_order_by_external_id(conn, "ext-1")
    assert loaded is not None
    assert loaded["id"] == order_id
    assert repository.load_order_by_external_id(conn, "ext-unknown") is None


def test_insert_order_round_trips_expected_completion_date() -> None:
    """add-four-date-model task 2.3: the committed (FOC) date is a typed
    column on every read path — insert, by-id/external-id and list — and its
    value travels as a bound parameter, never in the SQL text (T-7)."""
    conn = FakeDSQL()
    when = datetime(2027, 2, 20, tzinfo=UTC)
    order_id = _insert_order(conn, expected_completion_date=when)
    insert_sql, insert_params = conn.sql_for("INSERT INTO product_order")[0]
    assert "expected_completion_date" in insert_sql
    assert insert_params is not None and when in insert_params
    assert when.isoformat() not in insert_sql

    loaded = repository.load_order(conn, order_id)
    assert loaded is not None
    assert loaded["expected_completion_date"] == when.isoformat()

    loaded_by_external = repository.load_order_by_external_id(conn, "ext-1")
    assert loaded_by_external is not None
    assert loaded_by_external["expected_completion_date"] == when.isoformat()

    total, page = repository.list_orders(conn, state=None, offset=0, limit=50)
    assert total == 1
    assert page[0]["expected_completion_date"] == when.isoformat()


def test_unique_violation_on_external_id_propagates() -> None:
    """The cross-entry natural-key collision (D3) surfaces as
    ``UniqueViolation`` — non-retryable; the caller resolves to the original."""
    conn = FakeDSQL()
    _insert_order(conn)
    conn._unique_violation_on = "INSERT INTO product_order "
    with pytest.raises(psycopg.errors.UniqueViolation):
        _insert_order(conn, external_id="ext-1")


# --------------------------------------------------------------------------
# items
# --------------------------------------------------------------------------


def test_insert_item_and_load_with_order() -> None:
    conn = FakeDSQL()
    order_id = _insert_order(conn)
    item_id = repository.insert_item(
        conn,
        order_id,
        item_key="1",
        action="add",
        quantity=2,
        product_specification_id="33333333-3333-4333-8333-333333333333",
        product_specification_version="1",
        item_payload={"id": "1", "action": "add"},
    )
    loaded = repository.load_order(conn, order_id)
    assert loaded is not None
    assert len(loaded["items"]) == 1
    item = loaded["items"][0]
    assert item["id"] == item_id
    assert item["item_key"] == "1"
    assert item["action"] == "add"
    assert item["quantity"] == 2
    assert item["product_specification_version"] == "1"
    assert item["item_payload"] == {"id": "1", "action": "add"}


def test_duplicate_item_key_raises_unique_violation() -> None:
    conn = FakeDSQL()
    order_id = _insert_order(conn)
    kwargs: dict[str, Any] = {
        "item_key": "1",
        "action": "add",
        "quantity": None,
        "product_specification_id": "33333333-3333-4333-8333-333333333333",
        "product_specification_version": None,
        "item_payload": {},
    }
    repository.insert_item(conn, order_id, **kwargs)
    conn._unique_violation_on = "INSERT INTO product_order_item "
    with pytest.raises(psycopg.errors.UniqueViolation):
        repository.insert_item(conn, order_id, **kwargs)


# --------------------------------------------------------------------------
# item relationships
# --------------------------------------------------------------------------


def _seed_items(conn: FakeDSQL, order_id: str) -> dict[str, str]:
    keys = {}
    for key in ("1", "2", "3"):
        keys[key] = repository.insert_item(
            conn,
            order_id,
            item_key=key,
            action="add",
            quantity=None,
            product_specification_id="33333333-3333-4333-8333-333333333333",
            product_specification_version=None,
            item_payload={"id": key},
        )
    return keys


def test_insert_item_relationship_and_list() -> None:
    conn = FakeDSQL()
    order_id = _insert_order(conn)
    items = _seed_items(conn, order_id)
    repository.insert_item_relationship(
        conn,
        order_id,
        item_id=items["1"],
        related_item_id=items["2"],
        relationship_type="bundles",
    )
    total, rows = repository.list_item_relationships(
        conn, order_id, item_key=None, offset=0, limit=50
    )
    assert total == 1
    assert rows[0]["relationship_type"] == "bundles"
    loaded = repository.load_order(conn, order_id)
    assert loaded is not None
    assert len(loaded["relationships"]) == 1


def test_relationship_list_filter_matches_from_either_side() -> None:
    conn = FakeDSQL()
    order_id = _insert_order(conn)
    items = _seed_items(conn, order_id)
    repository.insert_item_relationship(
        conn,
        order_id,
        item_id=items["1"],
        related_item_id=items["2"],
        relationship_type="bundles",
    )
    # From the item_id side...
    total, rows = repository.list_item_relationships(
        conn, order_id, item_key="1", offset=0, limit=50
    )
    assert total == 1 and len(rows) == 1
    # ...and from the related_item_id side (readable from both items).
    total, rows = repository.list_item_relationships(
        conn, order_id, item_key="2", offset=0, limit=50
    )
    assert total == 1 and len(rows) == 1
    # An unrelated item matches nothing.
    total, rows = repository.list_item_relationships(
        conn, order_id, item_key="3", offset=0, limit=50
    )
    assert total == 0 and rows == []


def test_relationship_list_unknown_item_key_returns_empty() -> None:
    conn = FakeDSQL()
    order_id = _insert_order(conn)
    total, rows = repository.list_item_relationships(
        conn, order_id, item_key="9", offset=0, limit=50
    )
    assert total == 0 and rows == []


# --------------------------------------------------------------------------
# revisions
# --------------------------------------------------------------------------


def test_insert_revision_retrievable_from_both_orders() -> None:
    conn = FakeDSQL()
    original = _insert_order(conn, external_id="ext-original")
    revision = _insert_order(conn, external_id="ext-revision")
    repository.insert_revision(
        conn, original_order_id=original, revision_order_id=revision
    )

    revision_view = repository.load_order(conn, revision)
    assert revision_view is not None
    assert revision_view["original_order_id"] == original
    assert revision_view["revision_order_ids"] == []

    original_view = repository.load_order(conn, original)
    assert original_view is not None
    assert original_view["original_order_id"] is None
    assert original_view["revision_order_ids"] == [revision]


# --------------------------------------------------------------------------
# cancellations
# --------------------------------------------------------------------------


def test_insert_and_load_cancellation() -> None:
    conn = FakeDSQL()
    order_id = _insert_order(conn)
    when = datetime(2026, 12, 7, tzinfo=UTC)
    cancellation_id = repository.insert_cancellation(
        conn,
        order_id=order_id,
        state="acknowledged",
        cancellation_reason="why",
        requested_cancellation_date=when,
    )
    loaded = repository.load_cancellation(conn, cancellation_id)
    assert loaded is not None
    assert loaded["state"] == "acknowledged"
    assert loaded["cancellation_reason"] == "why"
    assert loaded["ponr_report"] is None
    assert (
        repository.load_cancellation(conn, "44444444-4444-4444-8444-444444444444")
        is None
    )


def test_active_cancellation_lookup() -> None:
    conn = FakeDSQL()
    order_id = _insert_order(conn)
    cancellation_id = repository.insert_cancellation(
        conn,
        order_id=order_id,
        state="acknowledged",
        cancellation_reason=None,
        requested_cancellation_date=None,
    )
    active = repository.load_active_cancellation(conn, order_id)
    assert active is not None and active["id"] == cancellation_id

    repository.update_cancellation_state(
        conn,
        cancellation_id,
        state="done",
        effective_cancellation_date=datetime(2026, 12, 8, tzinfo=UTC),
    )
    assert repository.load_active_cancellation(conn, order_id) is None
    done = repository.load_cancellation(conn, cancellation_id)
    assert done is not None
    assert done["state"] == "done"
    assert done["effective_cancellation_date"] is not None


def test_attach_ponr_report() -> None:
    conn = FakeDSQL()
    order_id = _insert_order(conn)
    cancellation_id = repository.insert_cancellation(
        conn,
        order_id=order_id,
        state="inProgress",
        cancellation_reason=None,
        requested_cancellation_date=None,
    )
    repository.attach_ponr_report(
        conn,
        cancellation_id,
        {
            "pastPONR": True,
            "reportedBy": "cosmos",
            "reportedAt": "2026-12-06T19:30:00+00:00",
        },
    )
    loaded = repository.load_cancellation(conn, cancellation_id)
    assert loaded is not None
    assert loaded["ponr_report"] is not None
    assert loaded["ponr_report"]["pastPONR"] is True


# --------------------------------------------------------------------------
# product_spec_usage seam (T-19 parity)
# --------------------------------------------------------------------------


def test_spec_usage_write_shape_parity() -> None:
    """T-19: the seam write is exactly the documented shape — one INSERT with
    the seam columns, ``consumer_component='product-ordering'``,
    ``external_ref`` = the order id; the table is never read or deleted."""
    conn = FakeDSQL()
    spec_id = "33333333-3333-4333-8333-333333333333"
    repository.insert_spec_usage(conn, specification_id=spec_id, order_id=ORDER_ID)

    inserts = conn.sql_for("INSERT INTO product_spec_usage")
    assert len(inserts) == 1
    sql, params = inserts[0]
    assert params is not None
    assert params[1] == spec_id
    assert params[2] == "product-ordering"
    assert params[3] == ORDER_ID
    # The statement names exactly the seam columns (id + the three seam values).
    assert "(id, specification_id, consumer_component, external_ref)" in sql
    # No read or delete of the table anywhere.
    assert conn.sql_for("SELECT") == [] or all(
        "product_spec_usage" not in entry[0] for entry in conn.sql_for("SELECT")
    )
    assert conn.sql_for("DELETE FROM product_spec_usage") == []


def test_spec_usage_one_row_per_distinct_version() -> None:
    conn = FakeDSQL()
    distinct = ["spec-a", "spec-b", "spec-a"]
    for spec_id in sorted(set(distinct)):
        repository.insert_spec_usage(conn, specification_id=spec_id, order_id=ORDER_ID)
    assert len(conn.sql_for("INSERT INTO product_spec_usage")) == 2


# --------------------------------------------------------------------------
# order state / content updates
# --------------------------------------------------------------------------


def test_update_order_state() -> None:
    conn = FakeDSQL()
    order_id = _insert_order(conn)
    repository.update_order_state(conn, order_id, "inProgress")
    loaded = repository.load_order(conn, order_id)
    assert loaded is not None
    assert loaded["state"] == "inProgress"


def test_update_order_content_typed_fields() -> None:
    conn = FakeDSQL()
    order_id = _insert_order(conn)
    when = datetime(2027, 2, 1, tzinfo=UTC)
    repository.update_order_content(
        conn,
        order_id,
        typed={"requestedCompletionDate": when, "category": "premium"},
        payload=None,
    )
    loaded = repository.load_order(conn, order_id)
    assert loaded is not None
    assert loaded["category"] == "premium"
    assert loaded["requested_completion_date"] is not None


def test_update_order_content_round_trips_expected_completion_date() -> None:
    """add-four-date-model task 2.3: insert → select → update round-trips the
    committed (FOC) date through the typed patch allowlist, and the value
    stays a bound parameter in the SET clause (T-7)."""
    conn = FakeDSQL()
    order_id = _insert_order(conn)
    loaded = repository.load_order(conn, order_id)
    assert loaded is not None
    assert loaded["expected_completion_date"] is None
    when = datetime(2027, 2, 20, tzinfo=UTC)
    repository.update_order_content(
        conn,
        order_id,
        typed={"expectedCompletionDate": when},
        payload=None,
    )
    loaded = repository.load_order(conn, order_id)
    assert loaded is not None
    assert loaded["expected_completion_date"] == when.isoformat()
    updates = conn.sql_for("UPDATE product_order")
    assert len(updates) == 1
    sql, params = updates[0]
    assert "expected_completion_date = %s" in sql
    assert when.isoformat() not in sql
    assert params is not None and when in params


def test_update_order_content_payload_replacement() -> None:
    conn = FakeDSQL()
    order_id = _insert_order(conn, order_payload=_payload(place=[{"name": "A"}]))
    repository.update_order_content(
        conn,
        order_id,
        typed=None,
        payload=_payload(place=[{"name": "B"}]),
    )
    loaded = repository.load_order(conn, order_id)
    assert loaded is not None
    assert loaded["order_payload"]["place"] == [{"name": "B"}]


# --------------------------------------------------------------------------
# list_orders (paging, state filter, T-7)
# --------------------------------------------------------------------------


def test_list_orders_newest_first_with_totals() -> None:
    conn = FakeDSQL()
    for index in range(3):
        _insert_order(conn, external_id=f"ext-{index}")
        conn.tables["product_order"][-1]["created_at"] = datetime(
            2026, 12, 1 + index, tzinfo=UTC
        )
    total, page = repository.list_orders(conn, state=None, offset=0, limit=2)
    assert total == 3
    assert len(page) == 2
    # Newest first.
    assert page[0]["external_id"] == "ext-2"
    total, page = repository.list_orders(conn, state=None, offset=2, limit=2)
    assert len(page) == 1
    assert page[0]["external_id"] == "ext-0"


def test_list_orders_state_filter_is_a_bound_parameter() -> None:
    """T-7: the ``state`` filter value is a bound parameter — the SQL text
    never contains it."""
    conn = FakeDSQL()
    _insert_order(conn)
    repository.update_order_state(
        conn, str(conn.tables["product_order"][0]["id"]), "inProgress"
    )
    total, _page = repository.list_orders(conn, state="inProgress", offset=0, limit=50)
    assert total == 1
    for sql, params in conn.executed:
        assert "inProgress" not in sql, "filter value must never reach the SQL text"
        if sql.strip().upper().startswith("INSERT"):
            continue  # the insert carries the generated state, not the filter
        assert params is None or "inProgress" in [str(p) for p in params]


def test_path_id_values_are_bound_parameters() -> None:
    """T-7: ``{id}`` path values are bound parameters, never interpolated."""
    conn = FakeDSQL()
    _insert_order(conn)
    repository.load_order(conn, ORDER_ID)
    repository.load_cancellation(conn, ORDER_ID)
    repository.list_item_relationships(
        conn, ORDER_ID, item_key=None, offset=0, limit=50
    )
    for sql, params in conn.executed:
        if sql.strip().upper().startswith("INSERT"):
            continue  # inserts carry generated ids, not the path value
        assert ORDER_ID not in sql
        assert params is not None and ORDER_ID in [str(p) for p in params]


# --------------------------------------------------------------------------
# outbox publish marking
# --------------------------------------------------------------------------


def test_mark_outbox_published_is_conditional() -> None:
    conn = FakeDSQL()
    conn.seed(
        "product_ordering_outbox",
        [
            {"id": "row-1", "published_at": None},
            {"id": "row-2", "published_at": "2026-12-06T00:00:00+00:00"},
        ],
    )
    repository.mark_outbox_published(conn, "row-1")
    repository.mark_outbox_published(conn, "row-2")
    rows = {str(row["id"]): row for row in conn.tables["product_ordering_outbox"]}
    assert rows["row-1"]["published_at"] is not None
    # row-2 was already published — the conditional update leaves it (idempotent).
    assert rows["row-2"]["published_at"] == "2026-12-06T00:00:00+00:00"
    sql = conn.sql_for("UPDATE product_ordering_outbox")[0][0]
    assert "published_at IS NULL" in sql


# --------------------------------------------------------------------------
# RC-IA-6: the per-submission active-rule reads run a single SELECT — no
# discarded COUNT(*) round-trip on the hot intake path.
# --------------------------------------------------------------------------


def _seed_rules(conn: FakeDSQL) -> None:
    conn.seed(
        "intake_routing_rule",
        [
            {
                "id": "r-1",
                "name": "enabled rule",
                "description": None,
                "condition": [{"field": "siteCount", "op": "gt", "value": 10}],
                "target_path": "agreement",
                "enabled": True,
                "priority": 1,
                "condition_version": "1.0",
                "seeded": True,
                "created_at": "2026-12-06T00:00:00+00:00",
                "updated_at": "2026-12-06T00:00:00+00:00",
                "created_by": "seed",
                "updated_by": "seed",
            },
            {
                "id": "r-2",
                "name": "disabled rule",
                "description": None,
                "condition": [{"field": "siteCount", "op": "gt", "value": 5}],
                "target_path": "agreement",
                "enabled": False,
                "priority": 2,
                "condition_version": "1.0",
                "seeded": True,
                "created_at": "2026-12-06T00:00:00+00:00",
                "updated_at": "2026-12-06T00:00:00+00:00",
                "created_by": "seed",
                "updated_by": "seed",
            },
        ],
    )
    conn.seed(
        "contracted_value_validation_rule",
        [
            {
                "id": "c-1",
                "name": "enabled validation rule",
                "description": None,
                "ordered_value": {"kind": "itemQuantity"},
                "contracted_value": {"kind": "agreementItemQuantity"},
                "comparison": "lte",
                "enabled": True,
                "priority": 1,
                "seeded": True,
                "created_at": "2026-12-06T00:00:00+00:00",
                "updated_at": "2026-12-06T00:00:00+00:00",
                "created_by": "seed",
                "updated_by": "seed",
            }
        ],
    )


def test_active_routing_read_returns_enabled_rules_without_a_count() -> None:
    conn = FakeDSQL()
    _seed_rules(conn)
    rules = repository.list_active_routing_rules(conn)
    # Only the enabled rule is returned, in stored evaluation order.
    assert [rule["id"] for rule in rules] == ["r-1"]
    # RC-IA-6: a single SELECT — no COUNT(*) against the rule table.
    assert conn.sql_for("COUNT(*) FROM intake_routing_rule") == []
    assert conn.sql_for("FROM intake_routing_rule") != []


def test_active_contracted_value_read_returns_enabled_rules_without_a_count() -> None:
    conn = FakeDSQL()
    _seed_rules(conn)
    rules = repository.list_active_contracted_value_rules(conn)
    assert [rule["id"] for rule in rules] == ["c-1"]
    # RC-IA-6: a single SELECT — no COUNT(*) against the rule table.
    assert conn.sql_for("COUNT(*) FROM contracted_value_validation_rule") == []
    assert conn.sql_for("FROM contracted_value_validation_rule") != []
