"""Repository tests: every work function against the in-memory fake executor,
plus the T-7 parameter-binding proof (values are bound parameters, never
interpolated into SQL text)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fakedb import FakeDSQL

from service_ordering import repository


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
# content patch + outbox marking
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


def test_mark_outbox_published_is_conditional(conn: FakeDSQL) -> None:
    repository.mark_outbox_published(conn, "row-1")
    sql, params = conn.executed[-1]
    assert "published_at = now()" in sql
    assert "published_at IS NULL" in sql  # the conditional guard (T-14)
    assert params == ("row-1",)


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
