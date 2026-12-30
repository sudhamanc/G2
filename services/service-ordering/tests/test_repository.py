"""Repository tests: every work function against the in-memory fake executor,
plus the T-7 parameter-binding proof (values are bound parameters, never
interpolated into SQL text)."""

from __future__ import annotations

import ast
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fakedb import FakeDSQL
from galaxy_common.db import ConnectionProvider
from galaxy_common.events import OutboxRow
from galaxy_common.outbox import OutboxBinding

from service_ordering import events, repository


@pytest.fixture
def conn() -> FakeDSQL:
    return FakeDSQL()


# --------------------------------------------------------------------------
# service_order
# --------------------------------------------------------------------------


def test_insert_and_load_service_order(conn: FakeDSQL) -> None:
    order_id = repository.insert_service_order(
        conn,
        product_order_id="po-1",
        order_payload={"description": "d", "relatedParty": [{"role": "customer"}]},
        category="enterprise",
        description="d",
        priority="1",
        requested_start_date=datetime(2026, 12, 1, tzinfo=UTC),
        requested_completion_date=None,
    )
    loaded = repository.load_service_order(conn, order_id)
    assert loaded is not None
    assert loaded["product_order_id"] == "po-1"
    assert loaded["state"] == "acknowledged"
    assert loaded["category"] == "enterprise"
    assert loaded["order_payload"]["relatedParty"] == [{"role": "customer"}]
    assert loaded["items"] == []


def test_load_unknown_service_order_is_none(conn: FakeDSQL) -> None:
    assert repository.load_service_order(conn, "nope") is None


def test_load_service_order_carries_items(conn: FakeDSQL) -> None:
    order_id = repository.insert_service_order(
        conn,
        product_order_id="po-1",
        order_payload={},
        category=None,
        description=None,
        priority=None,
        requested_start_date=None,
        requested_completion_date=None,
    )
    item_id = repository.insert_service_order_item(
        conn,
        order_id,
        product_order_item_id="1",
        service_specification_id="ss-1",
        service_role="CFS",
        site_id="site-a",
        rule_version_id="rv-1",
        rule_version_number=1,
        characteristics={"bandwidthMbps": 500},
    )
    loaded = repository.load_service_order(conn, order_id)
    assert loaded is not None
    assert len(loaded["items"]) == 1
    item = loaded["items"][0]
    assert item["id"] == item_id
    assert item["product_order_item_id"] == "1"
    assert item["service_specification_id"] == "ss-1"
    assert item["site_id"] == "site-a"
    assert item["characteristics"] == {"bandwidthMbps": 500}
    assert item["past_ponr"] is False


def test_load_service_orders_by_product_order(conn: FakeDSQL) -> None:
    for product_order_id in ("po-1", "po-1", "po-2"):
        order_id = repository.insert_service_order(
            conn,
            product_order_id=product_order_id,
            order_payload={},
            category=None,
            description=None,
            priority=None,
            requested_start_date=None,
            requested_completion_date=None,
        )
        repository.insert_service_order_item(
            conn,
            order_id,
            product_order_item_id="1",
            service_specification_id="ss-1",
            service_role="CFS",
            site_id=None,
            rule_version_id="rv-1",
            rule_version_number=1,
            characteristics={},
        )
    orders = repository.load_service_orders_by_product_order(conn, "po-1")
    assert len(orders) == 2
    assert all(order["product_order_id"] == "po-1" for order in orders)
    assert all(len(order["items"]) == 1 for order in orders)


def test_list_service_orders_paging_and_filters(conn: FakeDSQL) -> None:
    for index in range(5):
        order_id = repository.insert_service_order(
            conn,
            product_order_id=f"po-{index % 2}",
            order_payload={},
            category=None,
            description=None,
            priority=None,
            requested_start_date=None,
            requested_completion_date=None,
        )
        if index >= 3:
            repository.update_service_order_state(conn, order_id, "inProgress")
    total, page = repository.list_service_orders(
        conn, state=None, product_order_id=None, offset=0, limit=2
    )
    assert total == 5
    assert len(page) == 2

    total, page = repository.list_service_orders(
        conn, state="inProgress", product_order_id=None, offset=0, limit=50
    )
    assert total == 2
    assert all(order["state"] == "inProgress" for order in page)

    # ``po-{index % 2}`` over range(5): po-1 carries indices 1 and 3.
    total, page = repository.list_service_orders(
        conn, state=None, product_order_id="po-1", offset=0, limit=50
    )
    assert total == 2
    assert all(order["product_order_id"] == "po-1" for order in page)

    total, page = repository.list_service_orders(
        conn,
        state="inProgress",
        product_order_id="po-1",
        offset=0,
        limit=50,
    )
    # Only index 3 is both po-1 and inProgress (index 4 is po-0).
    assert total == 1
    assert all(
        order["state"] == "inProgress" and order["product_order_id"] == "po-1"
        for order in page
    )


# --------------------------------------------------------------------------
# decomposition_run
# --------------------------------------------------------------------------


def test_insert_and_load_decomposition_run(conn: FakeDSQL) -> None:
    run_id = repository.insert_decomposition_run(
        conn,
        product_order_id="po-1",
        kind="create",
        status="succeeded",
        referenced_product_order_id=None,
        service_order_id="so-1",
        failure_report=None,
        rule_versions_used=[
            {
                "productSpecificationVersionId": "psv-1",
                "ruleVersionId": "rv-1",
                "ruleVersionNumber": 1,
            }
        ],
        correlation_id="corr-1",
    )
    run = repository.load_decomposition_run(conn, "po-1")
    assert run is not None
    assert run["id"] == run_id
    assert run["kind"] == "create"
    assert run["status"] == "succeeded"
    assert run["service_order_id"] == "so-1"
    assert run["rule_versions_used"][0]["ruleVersionId"] == "rv-1"
    assert run["correlation_id"] == "corr-1"
    assert repository.load_decomposition_run(conn, "po-2") is None


def test_failed_run_carries_the_failure_report(conn: FakeDSQL) -> None:
    repository.insert_decomposition_run(
        conn,
        product_order_id="po-1",
        kind="create",
        status="failed",
        referenced_product_order_id=None,
        service_order_id=None,
        failure_report={
            "productOrderItemId": "item-2",
            "reasonCode": "NO_ACTIVE_RULE",
            "reason": "no applicable rule",
            "productSpecificationVersionId": "psv-3",
        },
        rule_versions_used=[],
        correlation_id="corr-1",
    )
    run = repository.load_decomposition_run(conn, "po-1")
    assert run is not None
    assert run["status"] == "failed"
    assert run["failure_report"]["productOrderItemId"] == "item-2"
    assert run["service_order_id"] is None


# --------------------------------------------------------------------------
# cancellations
# --------------------------------------------------------------------------


def test_cancellation_lifecycle(conn: FakeDSQL) -> None:
    cancellation_id = repository.insert_cancellation(
        conn,
        service_order_id="so-1",
        state="accepted",
        cancellation_reason="withdrawn",
        requested_cancellation_date=datetime(2026, 12, 7, tzinfo=UTC),
        completion_message=None,
    )
    active = repository.load_active_cancellation(conn, "so-1")
    assert active is not None
    assert active["id"] == cancellation_id

    repository.update_cancellation_state(
        conn,
        cancellation_id,
        state="done",
        effective_cancellation_date=datetime(2026, 12, 6, tzinfo=UTC),
    )
    assert repository.load_active_cancellation(conn, "so-1") is None
    loaded = repository.load_cancellation(conn, cancellation_id)
    assert loaded is not None
    assert loaded["state"] == "done"
    assert loaded["effective_cancellation_date"] is not None


def test_attach_ponr_report_blocks_with_the_report(conn: FakeDSQL) -> None:
    cancellation_id = repository.insert_cancellation(
        conn,
        service_order_id="so-1",
        state="accepted",
        cancellation_reason=None,
        requested_cancellation_date=None,
    )
    repository.attach_ponr_report(
        conn,
        cancellation_id,
        {
            "pastPONR": True,
            "items": [{"serviceOrderItemId": "item-1"}],
            "reportedAt": "x",
        },
    )
    loaded = repository.load_cancellation(conn, cancellation_id)
    assert loaded is not None
    assert loaded["ponr_report"]["pastPONR"] is True


# --------------------------------------------------------------------------
# revisions
# --------------------------------------------------------------------------


def test_revision_insert_and_reverse_lookup(conn: FakeDSQL) -> None:
    repository.insert_revision(
        conn,
        service_order_id="so-1",
        revision_order_id="rev-1",
        outcome="updated",
        details=[{"outcome": "updated"}],
    )
    revision = repository.load_revision_by_revision_order(conn, "rev-1")
    assert revision is not None
    assert revision["service_order_id"] == "so-1"
    assert revision["outcome"] == "updated"
    assert revision["details"] == [{"outcome": "updated"}]
    assert repository.load_revision_by_revision_order(conn, "rev-x") is None


# --------------------------------------------------------------------------
# item updates (revision path + PONR facts)
# --------------------------------------------------------------------------


def test_update_service_order_item_stamps_the_revision(conn: FakeDSQL) -> None:
    order_id = repository.insert_service_order(
        conn,
        product_order_id="po-1",
        order_payload={},
        category=None,
        description=None,
        priority=None,
        requested_start_date=None,
        requested_completion_date=None,
    )
    item_id = repository.insert_service_order_item(
        conn,
        order_id,
        product_order_item_id="1",
        service_specification_id="ss-1",
        service_role="CFS",
        site_id="site-a",
        rule_version_id="rv-1",
        rule_version_number=1,
        characteristics={"bandwidthMbps": 500},
    )
    repository.update_service_order_item(
        conn,
        item_id,
        action="modify",
        characteristics={"bandwidthMbps": 1000},
        last_applied_revision_id="rev-1",
    )
    items = repository.load_items(conn, order_id)
    assert items[0]["action"] == "modify"
    assert items[0]["characteristics"] == {"bandwidthMbps": 1000}
    assert items[0]["last_applied_revision_id"] == "rev-1"


def test_update_item_ponr_is_monotonic_true(conn: FakeDSQL) -> None:
    order_id = repository.insert_service_order(
        conn,
        product_order_id="po-1",
        order_payload={},
        category=None,
        description=None,
        priority=None,
        requested_start_date=None,
        requested_completion_date=None,
    )
    item_id = repository.insert_service_order_item(
        conn,
        order_id,
        product_order_item_id="1",
        service_specification_id="ss-1",
        service_role="CFS",
        site_id=None,
        rule_version_id="rv-1",
        rule_version_number=1,
        characteristics={},
    )
    repository.update_item_ponr(
        conn, item_id, ponr_details={"reportedBy": "cosmos", "reportedAt": "now"}
    )
    item = repository.load_item(conn, item_id)
    assert item is not None
    assert item["past_ponr"] is True
    assert item["ponr_details"] == {"reportedBy": "cosmos", "reportedAt": "now"}


# --------------------------------------------------------------------------
# content patch
# --------------------------------------------------------------------------


def test_update_service_order_content_typed_and_jsonb(conn: FakeDSQL) -> None:
    order_id = repository.insert_service_order(
        conn,
        product_order_id="po-1",
        order_payload={"relatedParty": [{"role": "customer", "id": "old"}]},
        category=None,
        description=None,
        priority=None,
        requested_start_date=None,
        requested_completion_date=None,
    )
    repository.update_service_order_content(
        conn,
        order_id,
        typed={"description": "new", "priority": "2"},
        payload={"relatedParty": [{"role": "customer", "id": "new"}]},
    )
    loaded = repository.load_service_order(conn, order_id)
    assert loaded is not None
    assert loaded["description"] == "new"
    assert loaded["priority"] == "2"
    assert loaded["order_payload"]["relatedParty"][0]["id"] == "new"


def test_update_service_order_content_touch_only(conn: FakeDSQL) -> None:
    order_id = repository.insert_service_order(
        conn,
        product_order_id="po-1",
        order_payload={},
        category=None,
        description=None,
        priority=None,
        requested_start_date=None,
        requested_completion_date=None,
    )
    repository.update_service_order_content(conn, order_id, typed={}, payload=None)
    loaded = repository.load_service_order(conn, order_id)
    assert loaded is not None  # still there; updated_at touched


def test_publish_rows_delegates_to_the_shared_outbox_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 2.2 (ADR-0032): the service publish tail is a signature-identical
    shim — ``publish_rows`` hands the rows and the provider straight to the
    shared :class:`~galaxy_common.outbox.OutboxBinding` bound to the
    component table."""
    binding = getattr(events, "OUTBOX", None)
    assert isinstance(binding, OutboxBinding), "no shared OUTBOX binding"
    assert binding.table == events.OUTBOX_TABLE

    captured: list[tuple[list[OutboxRow], ConnectionProvider | None]] = []

    def fake_publish(
        self: OutboxBinding,
        rows: Sequence[OutboxRow],
        *,
        provider: ConnectionProvider | None = None,
    ) -> None:
        captured.append((list(rows), provider))

    monkeypatch.setattr(OutboxBinding, "publish", fake_publish)
    rows = [OutboxRow(id="row-1", envelope={"id": "row-1"})]
    events.publish_rows(rows, provider=None)
    assert captured == [(rows, None)]


# --------------------------------------------------------------------------
# T-7: values are bound parameters, never interpolated into SQL text
# --------------------------------------------------------------------------


def test_filter_and_path_values_are_bound_parameters(conn: FakeDSQL) -> None:
    """The ``state``/``productOrderId`` filter values, the ``{id}`` path values
    and the paging numbers are bound parameters — the SQL text carries only
    fixed condition literals (T-7)."""
    hostile = "'; DROP TABLE service_order; --"
    repository.insert_service_order(
        conn,
        product_order_id="po-1",
        order_payload={},
        category=None,
        description=None,
        priority=None,
        requested_start_date=None,
        requested_completion_date=None,
    )
    repository.list_service_orders(
        conn,
        state="inProgress",
        product_order_id=hostile,
        offset=0,
        limit=10,
    )
    repository.load_service_order(conn, hostile)
    repository.load_decomposition_run(conn, hostile)
    for sql, params in conn.executed:
        assert hostile not in sql, f"value interpolated into SQL text: {sql!r}"
        assert "DROP TABLE" not in sql
    # The hostile values travelled as parameters.
    param_values = [value for _, params in conn.executed if params for value in params]
    assert hostile in param_values
    assert "inProgress" in param_values


def test_fields_selection_never_reaches_sql(conn: FakeDSQL) -> None:
    """``fields=`` is a post-query projection: the repository never sees it —
    the SQL text carries no caller-supplied attribute names (T-7)."""
    repository.list_service_orders(
        conn, state=None, product_order_id=None, offset=0, limit=50
    )
    for sql, _ in conn.executed:
        assert "fields" not in sql.lower()


# --------------------------------------------------------------------------
# composed-statement goldens (design §E.3): the Phase C migration onto the
# galaxy_common.db helpers regenerates byte-identical SQL text
# --------------------------------------------------------------------------

_ORDER_COLUMNS_GOLDEN = (
    "SELECT id, product_order_id, state, category, description, priority, "
    "requested_start_date, requested_completion_date, order_payload, "
    "created_at, updated_at FROM service_order"
)


def test_order_select_goldens_are_byte_identical() -> None:
    assert repository._SELECT_ORDER_BY_ID == (f"{_ORDER_COLUMNS_GOLDEN} WHERE id = %s")
    assert repository._SELECT_ORDERS_BY_PRODUCT_ORDER == (
        f"{_ORDER_COLUMNS_GOLDEN} WHERE product_order_id = %s ORDER BY created_at"
    )


def test_list_service_orders_sql_goldens_are_byte_identical(
    conn: FakeDSQL,
) -> None:
    repository.list_service_orders(
        conn, state=None, product_order_id=None, offset=7, limit=3
    )
    count_sql, count_params = conn.executed[0]
    select_sql, select_params = conn.executed[1]
    assert count_sql == "SELECT COUNT(*) FROM service_order"
    assert count_params == ()
    assert select_sql == (
        f"{_ORDER_COLUMNS_GOLDEN} ORDER BY created_at DESC LIMIT %s OFFSET %s"
    )
    assert select_params == (3, 7)

    repository.list_service_orders(
        conn, state="inProgress", product_order_id="po-1", offset=5, limit=10
    )
    count_sql, count_params = conn.executed[2]
    select_sql, select_params = conn.executed[3]
    assert count_sql == (
        "SELECT COUNT(*) FROM service_order WHERE state = %s AND product_order_id = %s"
    )
    assert count_params == ("inProgress", "po-1")
    assert select_sql == (
        f"{_ORDER_COLUMNS_GOLDEN} "
        "WHERE state = %s AND product_order_id = %s "
        "ORDER BY created_at DESC LIMIT %s OFFSET %s"
    )
    assert select_params == ("inProgress", "po-1", 10, 5)


def test_update_service_order_content_sql_golden(conn: FakeDSQL) -> None:
    repository.update_service_order_content(
        conn,
        "order-1",
        typed={"description": "new", "priority": "2"},
        payload={"relatedParty": []},
    )
    sql, params = conn.executed[-1]
    assert sql == (
        "UPDATE service_order SET description = %s, priority = %s, "
        "order_payload = %s, updated_at = now() WHERE id = %s"
    )
    assert params == ("new", "2", '{"relatedParty": []}', "order-1")


# --------------------------------------------------------------------------
# SQL composition is validated fail-closed (design §B semantics 1–3, §E.1)
# --------------------------------------------------------------------------


def test_hostile_column_identifier_is_rejected_at_composition_time(
    conn: FakeDSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hostile column reaching the paging composer raises ``ValueError``
    before any SQL text exists; the message never echoes the rejected value."""
    hostile = "id; DROP TABLE service_order"
    monkeypatch.setattr(repository, "_ORDER_COLUMNS", ("id", hostile))
    with pytest.raises(ValueError) as excinfo:
        repository.list_service_orders(
            conn, state=None, product_order_id=None, offset=0, limit=10
        )
    assert hostile not in str(excinfo.value)
    assert all("DROP TABLE" not in sql for sql, _ in conn.executed)


def test_hostile_patch_fragment_is_rejected_at_composition_time(
    conn: FakeDSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hostile SET fragment raises ``ValueError`` before any SQL text
    exists; the message never echoes the rejected value."""
    hostile = "description = %s; DROP TABLE service_order"
    monkeypatch.setitem(repository._PATCHABLE_COLUMNS, "description", hostile)
    with pytest.raises(ValueError) as excinfo:
        repository.update_service_order_content(
            conn, "order-1", typed={"description": "new"}, payload=None
        )
    assert hostile not in str(excinfo.value)
    assert conn.executed == []


# --------------------------------------------------------------------------
# scope-order-reads-to-assigned-customers (task 4.1): customer scoping
# --------------------------------------------------------------------------

_SCOPED_PREDICATE_GOLDEN = (
    "EXISTS (SELECT 1 FROM product_order_customer c "
    "WHERE c.product_order_id::text = service_order.product_order_id "
    "AND c.customer_key = ANY(%s))"
)


def test_list_product_order_customers_returns_sorted_keys(conn: FakeDSQL) -> None:
    conn.seed(
        "product_order_customer",
        [
            {
                "product_order_id": "po-1",
                "customer_key": "customer-b",
                "inherited": False,
            },
            {
                "product_order_id": "po-1",
                "customer_key": "customer-a",
                "inherited": True,
            },
            {
                "product_order_id": "po-2",
                "customer_key": "customer-c",
                "inherited": False,
            },
        ],
    )
    assert repository.list_product_order_customers(conn, "po-1") == [
        "customer-a",
        "customer-b",
    ]
    assert repository.list_product_order_customers(conn, "po-2") == ["customer-c"]
    assert repository.list_product_order_customers(conn, "po-unknown") == []


def test_service_order_product_order_id_returns_parent_or_none(
    conn: FakeDSQL,
) -> None:
    order_id = repository.insert_service_order(
        conn,
        product_order_id="po-1",
        order_payload={},
        category=None,
        description=None,
        priority=None,
        requested_start_date=None,
        requested_completion_date=None,
    )
    assert repository.service_order_product_order_id(conn, order_id) == "po-1"
    assert repository.service_order_product_order_id(conn, "unknown") is None


def test_projection_lookup_goldens_are_byte_identical() -> None:
    assert repository._SELECT_PRODUCT_ORDER_CUSTOMERS == (
        "SELECT customer_key FROM product_order_customer "
        "WHERE product_order_id = %s ORDER BY customer_key"
    )
    assert repository._SELECT_SERVICE_ORDER_PRODUCT_ORDER_ID == (
        "SELECT product_order_id FROM service_order WHERE id = %s"
    )


def test_list_service_orders_scoped_sql_goldens_are_byte_identical(
    conn: FakeDSQL,
) -> None:
    assert repository._LIST_SCOPED_CONDITION == _SCOPED_PREDICATE_GOLDEN

    repository.list_service_orders(
        conn,
        state=None,
        product_order_id=None,
        offset=0,
        limit=10,
        customer_scope=["customer-a"],
    )
    count_sql, count_params = conn.executed[-2]
    select_sql, select_params = conn.executed[-1]
    assert count_sql == (
        f"SELECT COUNT(*) FROM service_order WHERE {_SCOPED_PREDICATE_GOLDEN}"
    )
    assert count_params == (["customer-a"],)
    assert select_sql == (
        f"{_ORDER_COLUMNS_GOLDEN} "
        f"WHERE {_SCOPED_PREDICATE_GOLDEN} "
        "ORDER BY created_at DESC LIMIT %s OFFSET %s"
    )
    assert select_params == (["customer-a"], 10, 0)

    repository.list_service_orders(
        conn,
        state="inProgress",
        product_order_id="po-1",
        offset=2,
        limit=5,
        customer_scope=["customer-a", "customer-b"],
    )
    count_sql, count_params = conn.executed[-2]
    select_sql, select_params = conn.executed[-1]
    assert count_sql == (
        "SELECT COUNT(*) FROM service_order "
        "WHERE state = %s AND product_order_id = %s AND "
        f"{_SCOPED_PREDICATE_GOLDEN}"
    )
    assert count_params == ("inProgress", "po-1", ["customer-a", "customer-b"])
    assert select_sql == (
        f"{_ORDER_COLUMNS_GOLDEN} "
        "WHERE state = %s AND product_order_id = %s AND "
        f"{_SCOPED_PREDICATE_GOLDEN} "
        "ORDER BY created_at DESC LIMIT %s OFFSET %s"
    )
    assert select_params == (
        "inProgress",
        "po-1",
        ["customer-a", "customer-b"],
        5,
        2,
    )
    # Count and page share the identical predicate and bound params.
    assert count_params == select_params[:3]
    assert count_sql.count(_SCOPED_PREDICATE_GOLDEN) == 1
    assert select_sql.count(_SCOPED_PREDICATE_GOLDEN) == 1


def test_list_service_orders_scoped_keeps_only_assigned_customers(
    conn: FakeDSQL,
) -> None:
    def insert(product_order_id: str) -> str:
        return repository.insert_service_order(
            conn,
            product_order_id=product_order_id,
            order_payload={},
            category=None,
            description=None,
            priority=None,
            requested_start_date=None,
            requested_completion_date=None,
        )

    so_a = insert("po-a")
    so_a2 = insert("po-a")
    so_b = insert("po-b")
    insert("po-n")
    insert("cust-1")
    conn.seed(
        "product_order_customer",
        [
            {
                "product_order_id": "po-a",
                "customer_key": "customer-a",
                "inherited": False,
            },
            {
                "product_order_id": "po-b",
                "customer_key": "customer-b",
                "inherited": False,
            },
            {
                "product_order_id": "cust-1",
                "customer_key": "cust-1",
                "inherited": False,
            },
        ],
    )

    total, page = repository.list_service_orders(
        conn,
        state=None,
        product_order_id=None,
        offset=0,
        limit=50,
        customer_scope=["customer-a"],
    )
    assert total == 2
    assert {order["id"] for order in page} == {so_a, so_a2}
    assert all(order["product_order_id"] == "po-a" for order in page)
    assert so_b not in {order["id"] for order in page}

    # Unrestricted callers keep every service order, including those whose
    # product order has no customer (no projection rows).
    total, page = repository.list_service_orders(
        conn, state=None, product_order_id=None, offset=0, limit=50
    )
    assert total == 5
    assert {order["product_order_id"] for order in page} == {
        "po-a",
        "po-b",
        "po-n",
        "cust-1",
    }

    # No matching projection row => empty result, no error.
    total, page = repository.list_service_orders(
        conn,
        state=None,
        product_order_id=None,
        offset=0,
        limit=50,
        customer_scope=["customer-z"],
    )
    assert (total, page) == (0, [])

    # An empty scope matches nothing and returns (0, []) without error.
    total, page = repository.list_service_orders(
        conn,
        state=None,
        product_order_id=None,
        offset=0,
        limit=50,
        customer_scope=[],
    )
    assert (total, page) == (0, [])


def test_list_service_orders_scoped_counts_state_and_product_order_filter(
    conn: FakeDSQL,
) -> None:
    def insert(product_order_id: str, state: str | None = None) -> str:
        order_id = repository.insert_service_order(
            conn,
            product_order_id=product_order_id,
            order_payload={},
            category=None,
            description=None,
            priority=None,
            requested_start_date=None,
            requested_completion_date=None,
        )
        if state is not None:
            repository.update_service_order_state(conn, order_id, state)
        return order_id

    insert("po-a", "inProgress")
    insert("po-a")
    insert("po-b", "inProgress")
    conn.seed(
        "product_order_customer",
        [
            {
                "product_order_id": "po-a",
                "customer_key": "customer-a",
                "inherited": False,
            },
            {
                "product_order_id": "po-b",
                "customer_key": "customer-b",
                "inherited": False,
            },
        ],
    )

    total, page = repository.list_service_orders(
        conn,
        state="inProgress",
        product_order_id="po-b",
        offset=0,
        limit=50,
        customer_scope=["customer-a"],
    )
    assert (total, page) == (0, [])

    total, page = repository.list_service_orders(
        conn,
        state="inProgress",
        product_order_id=None,
        offset=0,
        limit=50,
        customer_scope=["customer-a"],
    )
    assert total == 1
    assert all(
        order["state"] == "inProgress" and order["product_order_id"] == "po-a"
        for order in page
    )

    total, page = repository.list_service_orders(
        conn,
        state="inProgress",
        product_order_id=None,
        offset=0,
        limit=50,
    )
    assert total == 2


def test_service_ordering_is_read_only_on_projection_and_never_reads_product_order() -> (
    None
):
    """Task 4.1 / threat-model T-10: service-ordering reads the narrow
    ``product_order_customer`` projection read-only and never reads the
    product-ordering ``product_order`` table or its stored payload."""
    src_dir = Path(__file__).resolve().parents[1] / "src"
    literals: list[str] = []
    for path in sorted(src_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        literals.extend(
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        )

    write_to_projection = re.compile(
        r"\b(?:insert\s+into|update|delete\s+from)\s+product_order_customer\b",
        re.IGNORECASE,
    )
    touches_product_order_table = re.compile(
        r"\b(?:from|join|into|update)\s+product_order\b",
        re.IGNORECASE,
    )
    reads_product_order_payload = re.compile(
        r"\bproduct_order\.order_payload\b", re.IGNORECASE
    )

    assert not any(write_to_projection.search(lit) for lit in literals)
    assert not any(touches_product_order_table.search(lit) for lit in literals)
    assert not any(reads_product_order_payload.search(lit) for lit in literals)
