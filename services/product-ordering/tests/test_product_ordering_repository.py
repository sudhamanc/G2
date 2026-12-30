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
from galaxy_common.outbox import OutboxBinding, mark_outbox_published
from product_ordering_fakedb import FakeDSQL

from product_ordering import deps, events, repository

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
# Outbox publish tail: shared binding + shared conditional mark (task 2.1)
# --------------------------------------------------------------------------


def test_outbox_binding_wires_the_product_ordering_registry_table() -> None:
    """The service's tail is the shared :class:`OutboxBinding`, bound to its
    registry table and the injectable ``deps.get_publisher`` factory (design
    §D / ADR-0032)."""
    binding = getattr(events, "OUTBOX", None)
    assert isinstance(binding, OutboxBinding)
    assert binding.table == events.OUTBOX_TABLE
    assert binding.table == "product_ordering_outbox"
    assert binding.publisher is deps.get_publisher


class _NoopPublisher:
    def publish(self, envelope: dict[str, Any]) -> None:
        pass


class _ConnProvider:
    def __init__(self, conn: FakeDSQL) -> None:
        self.conn = conn

    def connect(self) -> FakeDSQL:
        return self.conn

    def invalidate(self, conn: Any) -> None:
        pass


def test_publish_rows_delegates_to_the_shared_outbox_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``publish_rows`` is a signature-identical shim: the shared binding's
    ``publish`` receives the rows in write order and the explicit provider."""
    conn = FakeDSQL()
    row = events.write_state_change_event(
        conn, order_id=ORDER_ID, state="inProgress", correlation_id="corr-1"
    )
    calls: list[tuple[list[str], Any]] = []

    class _RecordingBinding:
        table = events.OUTBOX_TABLE

        def publish(self, rows: list[Any], *, provider: Any = None) -> None:
            calls.append(([r.id for r in rows], provider))

    deps.set_publisher(_NoopPublisher())
    monkeypatch.setattr(events, "OUTBOX", _RecordingBinding(), raising=False)
    provider = _ConnProvider(conn)
    events.publish_rows([row], provider=provider)
    assert calls == [([row.id], provider)]


def test_shared_conditional_mark_is_the_product_ordering_mark() -> None:
    """The duplicated repository mark is deleted; the shared conditional mark
    runs against product-ordering's registry table with the row id bound and
    leaves an already-published row untouched (scenario preserved in
    py-common since task 1.6)."""
    assert not hasattr(repository, "mark_outbox_published")
    conn = FakeDSQL()
    conn.seed(
        "product_ordering_outbox",
        [
            {"id": "row-1", "published_at": None},
            {"id": "row-2", "published_at": "2026-12-06T00:00:00+00:00"},
        ],
    )
    mark_outbox_published(conn, "row-1", events.OUTBOX_TABLE)
    mark_outbox_published(conn, "row-2", events.OUTBOX_TABLE)
    rows = {str(row["id"]): row for row in conn.tables["product_ordering_outbox"]}
    assert rows["row-1"]["published_at"] is not None
    # row-2 was already published — the conditional update leaves it (idempotent).
    assert rows["row-2"]["published_at"] == "2026-12-06T00:00:00+00:00"
    sql, params = conn.sql_for("UPDATE product_ordering_outbox")[0]
    assert "published_at = now()" in sql
    assert "published_at IS NULL" in sql
    assert params == ("row-1",)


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


# --------------------------------------------------------------------------
# Phase C — repository SQL composed through the validated galaxy_common.db
# helpers (design §E.1(a)/(b)/(c), ADR-0033)
# --------------------------------------------------------------------------


def test_call_time_statements_are_composed_through_the_validated_helpers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The migrated statements are composed via ``galaxy_common.db`` at call
    time, so identifier validation runs before any SQL text exists: an
    identifier failure raises ``ValueError`` and no statement executes."""
    from galaxy_common import db as db_module

    def _reject(_name: str) -> str:
        raise ValueError("invalid SQL identifier (must match SQL_IDENTIFIER_RE)")

    monkeypatch.setattr(db_module, "safe_identifier", _reject)

    # Pattern (b): the paged list helper (count_from + select_from).
    conn = FakeDSQL()
    with pytest.raises(ValueError):
        repository.list_orders(conn, state=None, offset=0, limit=10)
    assert conn.executed == []

    # Pattern (c): the dynamic patch-UPDATE builder (update_from).
    conn = FakeDSQL()
    with pytest.raises(ValueError):
        repository.update_order_content(
            conn, ORDER_ID, typed={"description": "x"}, payload=None
        )
    assert conn.executed == []


# --------------------------------------------------------------------------
# composed-statement goldens (task 3.2 / design §E.3)
# The Phase C migration regenerates the exact pre-migration SQL text —
# captured from the fakedb ``executed`` list before the helpers replaced the
# hand-built statements (byte-identity proof + regression pin).
# --------------------------------------------------------------------------

_ORDER_COLUMN_TEXT = (
    "id, external_id, state, category, description, priority, "
    "requested_start_date, requested_completion_date, "
    "expected_completion_date, order_payload, "
    "agreement_reference_id, agreement_reference_href, intake_path, "
    "contracted_value_validation, created_at, updated_at, "
    "order_classification, parent_order_id, project_external_id"
)
_ROUTING_RULE_COLUMN_TEXT = (
    "id, name, description, condition, target_path, enabled, priority, "
    "condition_version, seeded, created_at, updated_at, created_by, updated_by"
)
_CONTRACTED_VALUE_RULE_COLUMN_TEXT = (
    "id, name, description, ordered_value, contracted_value, comparison, "
    "enabled, priority, seeded, created_at, updated_at, created_by, updated_by"
)
_AUDIT_COLUMN_TEXT = (
    "id, entity_type, entity_id, order_id, action, actor_id, actor_type, "
    "correlation_id, old_values, new_values, context, recorded_at"
)


def test_composed_column_tuples_match_the_captured_column_lists() -> None:
    assert repository._ORDER_COLUMNS == tuple(_ORDER_COLUMN_TEXT.split(", "))
    assert repository._ROUTING_RULE_COLUMNS == tuple(
        _ROUTING_RULE_COLUMN_TEXT.split(", ")
    )
    assert repository._CONTRACTED_VALUE_RULE_COLUMNS == tuple(
        _CONTRACTED_VALUE_RULE_COLUMN_TEXT.split(", ")
    )
    assert repository._AUDIT_COLUMNS == tuple(_AUDIT_COLUMN_TEXT.split(", "))


def test_composed_select_constants_are_byte_identical() -> None:
    assert repository._SELECT_ORDER_BY_ID == (
        f"SELECT {_ORDER_COLUMN_TEXT} FROM product_order WHERE id = %s"
    )
    assert repository._SELECT_ORDER_BY_EXTERNAL_ID == (
        f"SELECT {_ORDER_COLUMN_TEXT} FROM product_order WHERE external_id = %s"
    )
    assert repository._SELECT_ROUTING_RULE_BY_ID == (
        f"SELECT {_ROUTING_RULE_COLUMN_TEXT} FROM intake_routing_rule WHERE id = %s"
    )
    assert repository._SELECT_CONTRACTED_VALUE_RULE_BY_ID == (
        f"SELECT {_CONTRACTED_VALUE_RULE_COLUMN_TEXT} "
        "FROM contracted_value_validation_rule WHERE id = %s"
    )


def test_composed_load_order_selects_are_byte_identical() -> None:
    conn = FakeDSQL()
    repository.load_order(conn, ORDER_ID)
    assert conn.executed[0][0] == (
        f"SELECT {_ORDER_COLUMN_TEXT} FROM product_order WHERE id = %s"
    )

    conn = FakeDSQL()
    repository.load_order_by_external_id(conn, "ext-1")
    assert conn.executed[0][0] == (
        f"SELECT {_ORDER_COLUMN_TEXT} FROM product_order WHERE external_id = %s"
    )


def test_composed_paged_list_sql_is_byte_identical() -> None:
    conn = FakeDSQL()
    repository.list_orders(conn, state="inProgress", offset=0, limit=50)
    assert conn.executed[0] == (
        "SELECT COUNT(*) FROM product_order WHERE state = %s",
        ("inProgress",),
    )
    assert conn.executed[1] == (
        (
            f"SELECT {_ORDER_COLUMN_TEXT} FROM product_order WHERE state = %s "
            "ORDER BY created_at DESC LIMIT %s OFFSET %s"
        ),
        ("inProgress", 50, 0),
    )

    conn = FakeDSQL()
    repository.list_orders(conn, state=None, offset=1, limit=20)
    assert conn.executed[0] == ("SELECT COUNT(*) FROM product_order", ())
    assert conn.executed[1] == (
        (
            f"SELECT {_ORDER_COLUMN_TEXT} FROM product_order "
            "ORDER BY created_at DESC LIMIT %s OFFSET %s"
        ),
        (20, 1),
    )

    conn = FakeDSQL()
    repository.list_item_relationships(
        conn, ORDER_ID, item_key=None, offset=0, limit=50
    )
    assert conn.executed[1] == (
        (
            "SELECT id, order_id, item_id, related_item_id, relationship_type, "
            "created_at FROM product_order_item_relationship "
            "WHERE order_id = %s ORDER BY created_at LIMIT %s OFFSET %s"
        ),
        (ORDER_ID, 50, 0),
    )


def test_composed_rule_list_sql_is_byte_identical() -> None:
    conn = FakeDSQL()
    repository.list_routing_rules(
        conn, enabled=True, target_path="agreement", offset=0, limit=10
    )
    assert conn.executed[0] == (
        (
            "SELECT COUNT(*) FROM intake_routing_rule "
            "WHERE enabled = %s AND target_path = %s"
        ),
        (True, "agreement"),
    )
    assert conn.executed[1] == (
        (
            f"SELECT {_ROUTING_RULE_COLUMN_TEXT} FROM intake_routing_rule "
            "WHERE enabled = %s AND target_path = %s "
            "ORDER BY priority ASC, created_at ASC LIMIT %s OFFSET %s"
        ),
        (True, "agreement", 10, 0),
    )

    conn = FakeDSQL()
    repository.list_routing_rules(
        conn, enabled=None, target_path=None, offset=0, limit=10
    )
    assert conn.executed[0] == ("SELECT COUNT(*) FROM intake_routing_rule", ())
    assert conn.executed[1] == (
        (
            f"SELECT {_ROUTING_RULE_COLUMN_TEXT} FROM intake_routing_rule "
            "ORDER BY priority ASC, created_at ASC LIMIT %s OFFSET %s"
        ),
        (10, 0),
    )

    conn = FakeDSQL()
    repository.list_active_routing_rules(conn)
    assert conn.executed[0] == (
        (
            f"SELECT {_ROUTING_RULE_COLUMN_TEXT} FROM intake_routing_rule "
            "WHERE enabled = %s ORDER BY priority ASC, created_at ASC"
        ),
        (True,),
    )

    conn = FakeDSQL()
    repository.list_contracted_value_rules(conn, enabled=True, offset=0, limit=10)
    assert conn.executed[0] == (
        "SELECT COUNT(*) FROM contracted_value_validation_rule WHERE enabled = %s",
        (True,),
    )
    assert conn.executed[1] == (
        (
            f"SELECT {_CONTRACTED_VALUE_RULE_COLUMN_TEXT} "
            "FROM contracted_value_validation_rule WHERE enabled = %s "
            "ORDER BY priority ASC, created_at ASC LIMIT %s OFFSET %s"
        ),
        (True, 10, 0),
    )

    conn = FakeDSQL()
    repository.list_active_contracted_value_rules(conn)
    assert conn.executed[0] == (
        (
            f"SELECT {_CONTRACTED_VALUE_RULE_COLUMN_TEXT} "
            "FROM contracted_value_validation_rule WHERE enabled = %s "
            "ORDER BY priority ASC, created_at ASC"
        ),
        (True,),
    )


def test_composed_patch_update_sql_is_byte_identical() -> None:
    when = datetime(2027, 2, 1, tzinfo=UTC)
    conn = FakeDSQL()
    repository.update_order_content(
        conn,
        ORDER_ID,
        typed={
            "description": "d",
            "category": "c",
            "priority": "p",
            "requestedStartDate": when,
            "requestedCompletionDate": when,
        },
        payload={"a": 1},
    )
    assert conn.executed[0][0] == (
        "UPDATE product_order SET description = %s, category = %s, priority = %s, "
        "requested_start_date = %s, requested_completion_date = %s, "
        "order_payload = %s, updated_at = now() WHERE id = %s"
    )

    conn = FakeDSQL()
    repository.update_order_content(conn, ORDER_ID, typed=None, payload={"a": 1})
    assert conn.executed[0][0] == (
        "UPDATE product_order SET order_payload = %s, updated_at = now() WHERE id = %s"
    )

    conn = FakeDSQL()
    repository.update_order_content(conn, ORDER_ID, typed=None, payload=None)
    assert conn.executed[0][0] == (
        "UPDATE product_order SET updated_at = now() WHERE id = %s"
    )

    conn = FakeDSQL()
    repository.update_routing_rule(
        conn,
        "r-1",
        typed={
            "name": "n",
            "description": "d",
            "condition": [],
            "target_path": "t",
            "enabled": True,
            "priority": 3,
        },
        updated_by="u",
    )
    assert conn.executed[0][0] == (
        "UPDATE intake_routing_rule SET name = %s, description = %s, "
        "condition = %s, target_path = %s, enabled = %s, priority = %s, "
        "updated_at = %s, updated_by = %s WHERE id = %s"
    )

    conn = FakeDSQL()
    repository.update_routing_rule(conn, "r-1", typed={}, updated_by=None)
    assert conn.executed[0][0] == (
        "UPDATE intake_routing_rule SET updated_at = %s, updated_by = %s WHERE id = %s"
    )

    conn = FakeDSQL()
    repository.update_contracted_value_rule(
        conn,
        "cv-1",
        typed={
            "name": "n",
            "description": "d",
            "ordered_value": {"a": 1},
            "contracted_value": {"b": 2},
            "comparison": "lte",
            "enabled": True,
            "priority": 3,
        },
        updated_by="u",
    )
    assert conn.executed[0][0] == (
        "UPDATE contracted_value_validation_rule SET name = %s, "
        "description = %s, ordered_value = %s, contracted_value = %s, "
        "comparison = %s, enabled = %s, priority = %s, updated_at = %s, "
        "updated_by = %s WHERE id = %s"
    )

    conn = FakeDSQL()
    repository.update_contracted_value_rule(conn, "cv-1", typed={}, updated_by=None)
    assert conn.executed[0][0] == (
        "UPDATE contracted_value_validation_rule SET updated_at = %s, "
        "updated_by = %s WHERE id = %s"
    )


def test_composed_audit_list_sql_is_byte_identical() -> None:
    when = datetime(2027, 2, 1, tzinfo=UTC)
    conn = FakeDSQL()
    repository.list_audit_records(
        conn,
        entity_id="e1",
        entity_type="et",
        action="a",
        actor_id="aid",
        actor_type="at",
        created_from=when,
        created_to=when,
        offset=0,
        limit=10,
    )
    where = (
        "WHERE entity_id = %s AND entity_type = %s AND action = %s "
        "AND actor_id = %s AND actor_type = %s "
        "AND recorded_at >= %s AND recorded_at <= %s"
    )
    assert conn.executed[0] == (
        f"SELECT COUNT(*) FROM audit_record {where}",
        ("e1", "et", "a", "aid", "at", when, when),
    )
    assert conn.executed[1] == (
        (
            f"SELECT {_AUDIT_COLUMN_TEXT} FROM audit_record {where} "
            "ORDER BY recorded_at DESC LIMIT %s OFFSET %s"
        ),
        ("e1", "et", "a", "aid", "at", when, when, 10, 0),
    )

    conn = FakeDSQL()
    repository.list_audit_records(conn)
    assert conn.executed[0] == ("SELECT COUNT(*) FROM audit_record", ())
    assert conn.executed[1] == (
        (
            f"SELECT {_AUDIT_COLUMN_TEXT} FROM audit_record "
            "ORDER BY recorded_at DESC LIMIT %s OFFSET %s"
        ),
        (50, 0),
    )


# --------------------------------------------------------------------------
# Customer-scoping projection helpers and scoped list_orders (task 2.2,
# design › Data model §§2–4; threat-model T-2, T-10, T-19, T-25)
# --------------------------------------------------------------------------

#: The fixed scoped-collection predicate (design › Data model §3) — the
#: customer keys are always a bound ``ANY(%s)`` parameter (T-19).
_SCOPED_EXISTS = (
    "EXISTS (SELECT 1 FROM product_order_customer c "
    "WHERE c.product_order_id = product_order.id "
    "AND c.customer_key = ANY(%s))"
)
_DELETE_CUSTOMERS_SQL = "DELETE FROM product_order_customer WHERE product_order_id = %s"
_INSERT_CUSTOMER_SQL = (
    "INSERT INTO product_order_customer "
    "(product_order_id, customer_key, inherited) VALUES (%s, %s, %s)"
)
_SELECT_CUSTOMERS_SQL = (
    "SELECT customer_key FROM product_order_customer "
    "WHERE product_order_id = %s ORDER BY customer_key"
)
_SELECT_CUSTOMER_ROWS_SQL = (
    "SELECT customer_key, inherited FROM product_order_customer "
    "WHERE product_order_id = %s ORDER BY customer_key"
)
_SELECT_PAYLOAD_SQL = "SELECT order_payload FROM product_order WHERE id = %s"
_SELECT_REVISIONS_SQL = (
    "SELECT revision_order_id FROM product_order_revision "
    "WHERE original_order_id = %s ORDER BY created_at"
)


def _seed_scoped_orders(conn: FakeDSQL) -> tuple[str, str, str]:
    po_a = _insert_order(conn, external_id="po-a")
    po_b = _insert_order(conn, external_id="po-b")
    po_n = _insert_order(conn, external_id="po-n")
    conn.seed_order_customer(po_a, "customer-a")
    conn.seed_order_customer(po_b, "customer-b")
    return po_a, po_b, po_n


def test_list_orders_scoped_predicate_constant_matches_design() -> None:
    assert repository._LIST_SCOPED_CONDITION == _SCOPED_EXISTS


def test_list_orders_scoped_filters_rows_and_totals() -> None:
    conn = FakeDSQL()
    po_a, _po_b, _po_n = _seed_scoped_orders(conn)
    total, page = repository.list_orders(
        conn, state=None, offset=0, limit=50, customer_scope=["customer-a"]
    )
    assert total == 1
    assert [order["id"] for order in page] == [po_a]


def test_list_orders_scoped_matches_any_assigned_key_once() -> None:
    conn = FakeDSQL()
    po = _insert_order(conn, external_id="po-multi")
    conn.seed_order_customer(po, "customer-a")
    conn.seed_order_customer(po, "customer-b")
    total, page = repository.list_orders(
        conn,
        state=None,
        offset=0,
        limit=50,
        customer_scope=["customer-a", "customer-b"],
    )
    assert total == 1
    assert [order["id"] for order in page] == [po]


def test_list_orders_scoped_state_filter_counts_only_visible_orders() -> None:
    conn = FakeDSQL()
    po_a, po_b, po_n = _seed_scoped_orders(conn)
    repository.update_order_state(conn, po_a, "inProgress")
    repository.update_order_state(conn, po_b, "inProgress")
    repository.update_order_state(conn, po_n, "inProgress")
    total, page = repository.list_orders(
        conn,
        state="inProgress",
        offset=0,
        limit=50,
        customer_scope=["customer-a"],
    )
    assert total == 1
    assert [order["id"] for order in page] == [po_a]


def test_list_orders_empty_scope_returns_zero_without_error() -> None:
    conn = FakeDSQL()
    _seed_scoped_orders(conn)
    total, page = repository.list_orders(
        conn, state=None, offset=0, limit=50, customer_scope=[]
    )
    assert total == 0
    assert page == []


def test_list_orders_scoped_sql_golden_is_byte_identical() -> None:
    conn = FakeDSQL()
    repository.list_orders(
        conn, state=None, offset=0, limit=50, customer_scope=["customer-a"]
    )
    assert conn.executed[0] == (
        f"SELECT COUNT(*) FROM product_order WHERE {_SCOPED_EXISTS}",
        (["customer-a"],),
    )
    assert conn.executed[1] == (
        (
            f"SELECT {_ORDER_COLUMN_TEXT} FROM product_order "
            f"WHERE {_SCOPED_EXISTS} "
            "ORDER BY created_at DESC LIMIT %s OFFSET %s"
        ),
        (["customer-a"], 50, 0),
    )


def test_list_orders_scoped_condition_order_is_state_then_scope() -> None:
    conn = FakeDSQL()
    repository.list_orders(
        conn,
        state="inProgress",
        offset=10,
        limit=20,
        customer_scope=["customer-a", "customer-b"],
    )
    assert conn.executed[0] == (
        (f"SELECT COUNT(*) FROM product_order WHERE state = %s AND {_SCOPED_EXISTS}"),
        ("inProgress", ["customer-a", "customer-b"]),
    )
    assert conn.executed[1] == (
        (
            f"SELECT {_ORDER_COLUMN_TEXT} FROM product_order "
            f"WHERE state = %s AND {_SCOPED_EXISTS} "
            "ORDER BY created_at DESC LIMIT %s OFFSET %s"
        ),
        ("inProgress", ["customer-a", "customer-b"], 20, 10),
    )


def test_list_orders_unscoped_sql_has_no_scope_predicate() -> None:
    conn = FakeDSQL()
    repository.list_orders(conn, state=None, offset=0, limit=50)
    assert "product_order_customer" not in conn.executed[0][0]
    assert "product_order_customer" not in conn.executed[1][0]


def test_list_orders_scoped_binds_customer_keys_as_parameters() -> None:
    conn = FakeDSQL()
    repository.list_orders(
        conn, state=None, offset=0, limit=50, customer_scope=["customer-a"]
    )
    for sql, params in conn.executed:
        assert "ANY(%s)" in sql
        assert "customer-a" not in sql
        assert params is not None
        assert ["customer-a"] in params


def test_replace_order_customers_stores_keys_as_own_rows() -> None:
    conn = FakeDSQL()
    order_id = _insert_order(conn)
    repository.replace_order_customers(conn, order_id, ["customer-b", "customer-a"])
    assert repository.list_order_customers(conn, order_id) == [
        "customer-a",
        "customer-b",
    ]
    assert repository.list_order_customer_rows(conn, order_id) == [
        ("customer-a", False),
        ("customer-b", False),
    ]


def test_replace_order_customers_replaces_previous_rows() -> None:
    conn = FakeDSQL()
    order_id = _insert_order(conn)
    repository.replace_order_customers(conn, order_id, ["customer-a"])
    repository.replace_order_customers(conn, order_id, ["customer-b"], inherited=True)
    assert repository.list_order_customer_rows(conn, order_id) == [("customer-b", True)]


def test_replace_order_customers_empty_clears_rows() -> None:
    conn = FakeDSQL()
    order_id = _insert_order(conn)
    repository.replace_order_customers(conn, order_id, ["customer-a"])
    repository.replace_order_customers(conn, order_id, [])
    assert repository.list_order_customers(conn, order_id) == []
    assert repository.list_order_customer_rows(conn, order_id) == []


def test_copy_order_customers_copies_source_rows_as_inherited() -> None:
    conn = FakeDSQL()
    source = _insert_order(conn, external_id="ext-source")
    target = _insert_order(conn, external_id="ext-target")
    repository.replace_order_customers(conn, source, ["customer-a", "cust-1"])
    repository.copy_order_customers(
        conn, source_order_id=source, target_order_id=target
    )
    assert repository.list_order_customer_rows(conn, target) == [
        ("cust-1", True),
        ("customer-a", True),
    ]
    # The source order's own rows are untouched.
    assert repository.list_order_customer_rows(conn, source) == [
        ("cust-1", False),
        ("customer-a", False),
    ]


def test_copy_order_customers_from_no_customer_source_writes_nothing() -> None:
    conn = FakeDSQL()
    source = _insert_order(conn, external_id="ext-source")
    target = _insert_order(conn, external_id="ext-target")
    repository.copy_order_customers(
        conn, source_order_id=source, target_order_id=target
    )
    assert repository.list_order_customers(conn, target) == []
    assert repository.list_order_customer_rows(conn, target) == []


def test_copy_order_customers_honours_inherited_flag() -> None:
    conn = FakeDSQL()
    source = _insert_order(conn, external_id="ext-source")
    target = _insert_order(conn, external_id="ext-target")
    repository.replace_order_customers(conn, source, ["customer-a"])
    repository.copy_order_customers(
        conn,
        source_order_id=source,
        target_order_id=target,
        inherited=False,
    )
    assert repository.list_order_customer_rows(conn, target) == [("customer-a", False)]


def test_load_order_payload_returns_payload_or_none() -> None:
    conn = FakeDSQL()
    payload = _payload(relatedParty=[{"role": "customer", "id": "customer-a"}])
    order_id = _insert_order(conn, order_payload=payload)
    assert repository.load_order_payload(conn, order_id) == payload
    assert repository.load_order_payload(conn, OTHER_ORDER_ID) is None


def test_list_revision_ids_returns_revisions_in_created_order() -> None:
    conn = FakeDSQL()
    original = _insert_order(conn, external_id="ext-original")
    first = _insert_order(conn, external_id="ext-rev-1")
    second = _insert_order(conn, external_id="ext-rev-2")
    repository.insert_revision(
        conn, original_order_id=original, revision_order_id=first
    )
    conn.tables["product_order_revision"][-1]["created_at"] = datetime(
        2026, 12, 1, tzinfo=UTC
    )
    repository.insert_revision(
        conn, original_order_id=original, revision_order_id=second
    )
    conn.tables["product_order_revision"][-1]["created_at"] = datetime(
        2026, 12, 2, tzinfo=UTC
    )
    assert repository.list_revision_ids(conn, original) == [first, second]
    assert repository.list_revision_ids(conn, first) == []


def test_replace_order_customers_sql_golden_is_byte_identical() -> None:
    conn = FakeDSQL()
    order_id = _insert_order(conn)
    conn.executed.clear()
    repository.replace_order_customers(conn, order_id, ["customer-a"], inherited=True)
    assert conn.executed == [
        (_DELETE_CUSTOMERS_SQL, (order_id,)),
        (_INSERT_CUSTOMER_SQL, (order_id, "customer-a", True)),
    ]


def test_copy_order_customers_sql_golden_is_byte_identical() -> None:
    conn = FakeDSQL()
    source = _insert_order(conn, external_id="ext-source")
    target = _insert_order(conn, external_id="ext-target")
    conn.seed_order_customer(source, "customer-a")
    conn.executed.clear()
    repository.copy_order_customers(
        conn, source_order_id=source, target_order_id=target
    )
    assert conn.executed == [
        (_SELECT_CUSTOMERS_SQL, (source,)),
        (_INSERT_CUSTOMER_SQL, (target, "customer-a", True)),
    ]


def test_list_order_customers_and_rows_sql_goldens_are_byte_identical() -> None:
    conn = FakeDSQL()
    conn.executed.clear()
    repository.list_order_customers(conn, ORDER_ID)
    assert conn.executed[0] == (_SELECT_CUSTOMERS_SQL, (ORDER_ID,))

    conn = FakeDSQL()
    conn.executed.clear()
    repository.list_order_customer_rows(conn, ORDER_ID)
    assert conn.executed[0] == (_SELECT_CUSTOMER_ROWS_SQL, (ORDER_ID,))


def test_load_order_payload_sql_golden_is_byte_identical() -> None:
    conn = FakeDSQL()
    conn.executed.clear()
    repository.load_order_payload(conn, ORDER_ID)
    assert conn.executed[0] == (_SELECT_PAYLOAD_SQL, (ORDER_ID,))


def test_list_revision_ids_sql_golden_is_byte_identical() -> None:
    conn = FakeDSQL()
    conn.executed.clear()
    repository.list_revision_ids(conn, ORDER_ID)
    assert conn.executed[0] == (_SELECT_REVISIONS_SQL, (ORDER_ID,))


def test_projection_helpers_use_bound_parameters_only() -> None:
    """T-19: every projection helper binds its values with ``%s`` — no value
    or identifier ever reaches the SQL text."""
    hostile = "customer-a'; DROP TABLE product_order_customer; --"
    conn = FakeDSQL()
    order_id = _insert_order(conn)
    source = _insert_order(conn, external_id="ext-source")
    conn.executed.clear()
    repository.replace_order_customers(conn, order_id, [hostile])
    repository.list_order_customers(conn, order_id)
    repository.list_order_customer_rows(conn, order_id)
    repository.copy_order_customers(
        conn, source_order_id=order_id, target_order_id=source
    )
    repository.load_order_payload(conn, order_id)
    repository.list_revision_ids(conn, order_id)
    for sql, params in conn.executed:
        assert hostile not in sql
        assert order_id not in sql
        assert "%s" in sql
        assert params is not None


def test_fakedb_seed_helpers_insert_directory_and_projection_rows() -> None:
    conn = FakeDSQL()
    conn.seed_customer_assignment("pm-1", "customer-a")
    conn.seed_program_assignment("pgm-1", "pm-1")
    conn.seed_order_customer(ORDER_ID, "customer-a", inherited=True)
    assert conn.tables["identity_customer_assignment"][0]["user_id"] == "pm-1"
    assert conn.tables["identity_customer_assignment"][0]["customer_key"] == (
        "customer-a"
    )
    assert (
        conn.tables["identity_program_assignment"][0]["program_manager_user_id"]
        == "pgm-1"
    )
    assert (
        conn.tables["identity_program_assignment"][0]["project_manager_user_id"]
        == "pm-1"
    )
    assert conn.tables["product_order_customer"][0]["product_order_id"] == ORDER_ID
    assert conn.tables["product_order_customer"][0]["customer_key"] == "customer-a"
    assert conn.tables["product_order_customer"][0]["inherited"] is True
