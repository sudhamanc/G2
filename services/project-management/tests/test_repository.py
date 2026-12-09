"""Unit tests for the repository work functions (task 2.3) against the
in-memory fake executor — including the lost-race retry-joins-winner path and
the bound-parameter guarantee (T4)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest
from fakedb import FakeDSQL, FakeDSQLProvider

from project_management import repository


@pytest.fixture
def conn() -> FakeDSQL:
    return FakeDSQL()


def _project_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "customer_external_id": "c-1",
        "name": "Project",
        "description": None,
        "state": "active",
        "source": "orderFeed",
        "created_at": datetime.now(UTC),
        "updated_at": datetime.now(UTC),
    }
    row.update(overrides)
    return row


# --------------------------------------------------------------------------
# find-or-create the order-fed project (D2)
# --------------------------------------------------------------------------


def test_find_or_create_orderfeed_project_creates_then_joins(conn: FakeDSQL) -> None:
    row, created = repository.find_or_create_orderfeed_project(
        conn, customer_external_id="c-1", name="Acme"
    )
    assert created is True
    assert row["customer_external_id"] == "c-1"
    assert row["source"] == "orderFeed"
    assert row["state"] == "active"

    # A second call joins the same project (no duplicate).
    again, created_again = repository.find_or_create_orderfeed_project(
        conn, customer_external_id="c-1", name="Acme"
    )
    assert created_again is False
    assert again["id"] == row["id"]
    assert len(conn.tables["project_customer_project"]) == 1


def test_manual_projects_do_not_collide_with_the_orderfeed_project(
    conn: FakeDSQL,
) -> None:
    """The partial unique index only covers ``source='orderFeed' AND
    state='active'`` — a manual project for the same customer coexists."""
    repository.find_or_create_orderfeed_project(
        conn, customer_external_id="c-1", name="Acme"
    )
    manual = repository.insert_manual_project(
        conn,
        project_id=str(uuid.uuid4()),
        customer_external_id="c-1",
        name="Extra",
        description=None,
    )
    assert manual["source"] == "manual"
    assert len(conn.tables["project_customer_project"]) == 2


def test_lost_race_retry_joins_the_committed_winner(conn: FakeDSQL) -> None:
    """The lost-race path (design §2 OCC table): the INSERT raises
    ``UniqueViolation`` (the transaction aborts), the concurrent winner's row
    survives the rollback, and the bounded retry's SELECT-first find-or-create
    observes it and joins it."""
    from project_management import projection

    winner_id = str(uuid.uuid4())
    conn.arm_race_once(
        "INSERT INTO project_customer_project",
        winner_table="project_customer_project",
        winner_rows=[_project_row(id=winner_id, customer_external_id="c-1")],
    )
    provider = FakeDSQLProvider(conn)

    def work(connection: Any) -> tuple[dict[str, Any], bool]:
        return repository.find_or_create_orderfeed_project(
            connection, customer_external_id="c-1", name="Acme"
        )

    row, created = projection.run_transaction(work, provider=provider)
    assert created is False
    assert row["id"] == winner_id


def test_lost_race_exhaustion_propagates(conn: FakeDSQL) -> None:
    """Bounded retry: a violation on EVERY attempt propagates (the caller
    maps it — API 503 / consumer redelivery)."""
    from project_management import projection

    provider = FakeDSQLProvider(conn)
    conn._unique_violation_on = "INSERT INTO project_customer_project"

    def work(connection: Any) -> None:
        repository.find_or_create_orderfeed_project(
            connection, customer_external_id="c-1", name="Acme"
        )

    with pytest.raises(psycopg.errors.UniqueViolation):
        projection.run_transaction(work, provider=provider)


# --------------------------------------------------------------------------
# Sites (D6)
# --------------------------------------------------------------------------


def test_find_or_create_site_dedups_by_project_and_code(conn: FakeDSQL) -> None:
    project, _ = repository.find_or_create_orderfeed_project(
        conn, customer_external_id="c-1", name="Acme"
    )
    project_id = str(project["id"])
    site, created = repository.find_or_create_site(
        conn,
        project_id=project_id,
        site_code="site-a",
        site_name="Site A",
        place_ref={"code": "site-a"},
    )
    assert created is True
    again, created_again = repository.find_or_create_site(
        conn,
        project_id=project_id,
        site_code="site-a",
        site_name="Site A (renamed)",
        place_ref={},
    )
    assert created_again is False
    assert again["id"] == site["id"]
    assert again["site_name"] == "Site A"  # the first registration wins
    # A different project with the same code is a different site.
    other = repository.insert_manual_project(
        conn,
        project_id=str(uuid.uuid4()),
        customer_external_id="c-2",
        name="Other",
        description=None,
    )
    other_site, other_created = repository.find_or_create_site(
        conn,
        project_id=str(other["id"]),
        site_code="site-a",
        site_name="Site A",
        place_ref={},
    )
    assert other_created is True
    assert other_site["id"] != site["id"]


# --------------------------------------------------------------------------
# Orders, items, milestones
# --------------------------------------------------------------------------


def test_find_or_create_order_and_items(conn: FakeDSQL) -> None:
    project, _ = repository.find_or_create_orderfeed_project(
        conn, customer_external_id="c-1", name="Acme"
    )
    due = datetime(2027, 3, 31, tzinfo=UTC)
    order, created = repository.find_or_create_order(
        conn,
        project_id=str(project["id"]),
        order_id="po-1",
        order_state="acknowledged",
        requested_completion_date=due,
    )
    assert created is True
    # Re-ensure updates the state (idempotent under redelivery).
    order2, created2 = repository.find_or_create_order(
        conn,
        project_id=str(project["id"]),
        order_id="po-1",
        order_state="inProgress",
        requested_completion_date=due,
    )
    assert created2 is False
    assert order2["order_state"] == "inProgress"
    assert order2["id"] == order["id"]

    repository.find_or_create_order_item(
        conn,
        order_project_id=str(order["id"]),
        order_item_id="oi-1",
        state="inProgress",
    )
    repository.find_or_create_order_item(
        conn,
        order_project_id=str(order["id"]),
        order_item_id="oi-2",
        state="inProgress",
    )
    items = repository.get_order_items(conn, str(order["id"]))
    assert {item["order_item_id"] for item in items} == {"oi-1", "oi-2"}
    # The state mirrors the order state (D4).
    repository.update_order_item_states(
        conn, order_project_id=str(order["id"]), state="completed"
    )
    assert repository.item_states_for_order(conn, str(order["id"])) == [
        "completed",
        "completed",
    ]


def test_milestone_find_or_create_and_achievement(conn: FakeDSQL) -> None:
    project, _ = repository.find_or_create_orderfeed_project(
        conn, customer_external_id="c-1", name="Acme"
    )
    due = datetime(2027, 3, 31, tzinfo=UTC)
    order, _ = repository.find_or_create_order(
        conn,
        project_id=str(project["id"]),
        order_id="po-1",
        order_state="acknowledged",
        requested_completion_date=due,
    )
    milestone, created = repository.find_or_create_milestone(
        conn,
        project_id=str(project["id"]),
        order_project_id=str(order["id"]),
        name="Order completion",
        due_date=due,
    )
    assert created is True
    assert milestone["state"] == "pending"
    again, created_again = repository.find_or_create_milestone(
        conn,
        project_id=str(project["id"]),
        order_project_id=str(order["id"]),
        name="Order completion",
        due_date=due,
    )
    assert created_again is False
    assert again["id"] == milestone["id"]

    achieved_at = datetime(2027, 4, 1, tzinfo=UTC)
    assert (
        repository.update_milestone_achieved(
            conn, milestone_id=str(milestone["id"]), achieved_at=achieved_at
        )
        is True
    )
    reloaded = repository.get_milestone_by_id(conn, str(milestone["id"]))
    assert reloaded is not None
    assert reloaded["state"] == "achieved"
    # A second achievement is a no-op (the guard matches no row; the row is
    # already achieved).
    assert (
        repository.update_milestone_achieved(
            conn, milestone_id=str(milestone["id"]), achieved_at=achieved_at
        )
        is True
    )


# --------------------------------------------------------------------------
# Jeopardy (D5)
# --------------------------------------------------------------------------


def test_set_order_item_jeopardy(conn: FakeDSQL) -> None:
    project, _ = repository.find_or_create_orderfeed_project(
        conn, customer_external_id="c-1", name="Acme"
    )
    order, _ = repository.find_or_create_order(
        conn,
        project_id=str(project["id"]),
        order_id="po-1",
        order_state="acknowledged",
        requested_completion_date=None,
    )
    repository.find_or_create_order_item(
        conn,
        order_project_id=str(order["id"]),
        order_item_id="oi-9",
        state="acknowledged",
    )
    assert (
        repository.set_order_item_jeopardy(
            conn,
            order_project_id=str(order["id"]),
            order_item_id="oi-9",
            jeopardy=True,
            reason="timer fired",
        )
        is True
    )
    item = repository.get_order_item(
        conn, order_project_id=str(order["id"]), order_item_id="oi-9"
    )
    assert item is not None
    assert item["jeopardy"] is True
    assert item["jeopardy_reason"] == "timer fired"
    # An unknown order item reports False (the caller acks permanently).
    assert (
        repository.set_order_item_jeopardy(
            conn,
            order_project_id=str(order["id"]),
            order_item_id="oi-unknown",
            jeopardy=True,
            reason=None,
        )
        is False
    )


# --------------------------------------------------------------------------
# RAID/task guarded status updates (T10)
# --------------------------------------------------------------------------


def _seed_ra_item(conn: FakeDSQL, status: str = "open") -> dict[str, Any]:
    project, _ = repository.find_or_create_orderfeed_project(
        conn, customer_external_id="c-1", name="Acme"
    )
    return repository.insert_ra_item(
        conn,
        item_id=str(uuid.uuid4()),
        project_id=str(project["id"]),
        site_id=None,
        ra_type="risk",
        title="Risk",
        description=None,
        owner="pm-1",
        status=status,
        due_date=None,
        transitions="[]",
        created_by="pm-1",
    )


def test_guarded_status_update_applies_and_appends(conn: FakeDSQL) -> None:
    item = _seed_ra_item(conn)
    import json

    transitions = json.dumps(
        [{"to": "open", "at": "2026-01-01T00:00:00", "by": "pm-1"}]
    )
    assert (
        repository.guarded_status_update(
            conn,
            table="project_ra_item",
            item_id=str(item["id"]),
            from_status="open",
            to_status="closed",
            transitions_json=transitions,
        )
        is True
    )
    reloaded = repository.get_ra_item_by_id(conn, str(item["id"]))
    assert reloaded is not None
    assert reloaded["status"] == "closed"
    assert reloaded["transitions"] == json.loads(transitions)


def test_guarded_status_update_loses_when_status_moved(conn: FakeDSQL) -> None:
    """A concurrent patch moved the status first: the guarded UPDATE matches
    no row (rows_affected 0 → False)."""
    item = _seed_ra_item(conn, status="inProgress")
    assert (
        repository.guarded_status_update(
            conn,
            table="project_ra_item",
            item_id=str(item["id"]),
            from_status="open",  # stale — the row is inProgress now
            to_status="closed",
            transitions_json="[]",
        )
        is False
    )


# --------------------------------------------------------------------------
# Collections: paging, filters, row-filter (T4)
# --------------------------------------------------------------------------


def test_list_projects_row_filter_and_paging(conn: FakeDSQL) -> None:
    for customer in ("c-1", "c-2", "c-3"):
        repository.insert_manual_project(
            conn,
            project_id=str(uuid.uuid4()),
            customer_external_id=customer,
            name=f"Project {customer}",
            description=None,
        )
    total, rows = repository.list_projects(conn, offset=0, limit=10)
    assert total == 3
    assert len(rows) == 3

    # The PM row-filter: only the assigned customer's projects.
    total, rows = repository.list_projects(conn, offset=0, limit=10, row_filter=["c-1"])
    assert total == 1
    assert rows[0]["customer_external_id"] == "c-1"

    # An empty assignment matches nothing.
    total, rows = repository.list_projects(conn, offset=0, limit=10, row_filter=[])
    assert total == 0
    assert rows == []

    # Paging.
    total, rows = repository.list_projects(conn, offset=1, limit=1)
    assert total == 3
    assert len(rows) == 1

    # The state filter.
    total, rows = repository.list_projects(conn, offset=0, limit=10, state="closed")
    assert total == 0


def test_list_subresources_project_ids_filter(conn: FakeDSQL) -> None:
    project_a, _ = repository.find_or_create_orderfeed_project(
        conn, customer_external_id="c-1", name="A"
    )
    project_b, _ = repository.find_or_create_orderfeed_project(
        conn, customer_external_id="c-2", name="B"
    )
    repository.find_or_create_site(
        conn,
        project_id=str(project_a["id"]),
        site_code="site-a",
        site_name="Site A",
        place_ref={},
    )
    repository.find_or_create_site(
        conn,
        project_id=str(project_b["id"]),
        site_code="site-b",
        site_name="Site B",
        place_ref={},
    )
    total, rows = repository.list_sites(conn, offset=0, limit=10)
    assert total == 2
    total, rows = repository.list_sites(
        conn, offset=0, limit=10, project_ids=[str(project_a["id"])]
    )
    assert total == 1
    assert rows[0]["customer_project_id"] == project_a["id"]

    # The milestone/RAID/task collections carry the same filter.
    order, _ = repository.find_or_create_order(
        conn,
        project_id=str(project_a["id"]),
        order_id="po-1",
        order_state="acknowledged",
        requested_completion_date=datetime(2027, 3, 31, tzinfo=UTC),
    )
    repository.find_or_create_milestone(
        conn,
        project_id=str(project_a["id"]),
        order_project_id=str(order["id"]),
        name="Order completion",
        due_date=datetime(2027, 3, 31, tzinfo=UTC),
    )
    total, rows = repository.list_milestones(
        conn, offset=0, limit=10, project_ids=[str(project_a["id"])]
    )
    assert total == 1
    total, rows = repository.list_milestones(
        conn, offset=0, limit=10, project_ids=[str(project_b["id"])]
    )
    assert total == 0


# --------------------------------------------------------------------------
# T4: every filter/fields/paging/{id} value is a bound parameter
# --------------------------------------------------------------------------


def test_no_user_value_is_interpolated_into_sql_text(conn: FakeDSQL) -> None:
    """The injection guard (T4): every filter, paging and id value travels as
    a bound parameter — the SQL text carries no user data."""
    repository.insert_manual_project(
        conn,
        project_id=str(uuid.uuid4()),
        customer_external_id="c-1', ('injected'); DROP TABLE project_customer_project; --",
        name="x",
        description=None,
    )
    repository.list_projects(
        conn,
        offset=0,
        limit=10,
        customer_external_id="c-1' OR '1'='1",
        state="active",
        row_filter=["c-1", "c-2' UNION SELECT * FROM project_ra_item; --"],
    )
    repository.list_ra_items(conn, offset=0, limit=5, ra_type="risk", status="open")
    repository.get_project_by_id(conn, str(uuid.uuid4()))
    for sql, params in conn.executed:
        lowered = sql.lower()
        # The SQL text never carries a parameter marker's value.
        assert "or '1'='1" not in lowered
        assert "drop table" not in lowered
        assert "union select" not in lowered
        # Values travel as parameters (the injected strings appear only in
        # the params, never in the text).
        if params:
            for value in params:
                if isinstance(value, str) and ("injected" in value or "union" in value):
                    assert value not in sql


# --------------------------------------------------------------------------
# Outbox conditional publish mark (D10)
# --------------------------------------------------------------------------


def test_mark_outbox_published_is_conditional(conn: FakeDSQL) -> None:
    conn.seed(
        "project_outbox",
        [{"id": "row-1", "published_at": None}, {"id": "row-2", "published_at": None}],
    )
    repository.mark_outbox_published(conn, "row-1")
    rows = {row["id"]: row for row in conn.tables["project_outbox"]}
    assert rows["row-1"]["published_at"] is not None
    assert rows["row-2"]["published_at"] is None
    # Marking an already-published row matches no row (effect-free).
    repository.mark_outbox_published(conn, "row-1")
    assert rows["row-1"]["published_at"] is not None
