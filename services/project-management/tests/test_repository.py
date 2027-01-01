"""Unit tests for the repository work functions (task 2.3) against the
in-memory fake executor — including the lost-race retry-joins-winner path and
the bound-parameter guarantee (T4)."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest
from fakedb import FakeDSQL, FakeDSQLProvider
from galaxy_common import directory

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
# Appointments (design §2, D1/D3 — task 2.2)
# --------------------------------------------------------------------------


def _seed_project(conn: FakeDSQL, customer: str = "c-1") -> str:
    project, _ = repository.find_or_create_orderfeed_project(
        conn, customer_external_id=customer, name="Acme"
    )
    return str(project["id"])


def _seed_site(conn: FakeDSQL, project_id: str, code: str) -> str:
    site, _ = repository.find_or_create_site(
        conn,
        project_id=project_id,
        site_code=code,
        site_name=f"Site {code}",
        place_ref={"code": code},
    )
    return str(site["id"])


def _book(
    conn: FakeDSQL,
    *,
    project_id: str,
    site_id: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    start = start or datetime(2027, 2, 10, 9, 0, tzinfo=UTC)
    end = end or datetime(2027, 2, 10, 11, 0, tzinfo=UTC)
    kwargs: dict[str, Any] = {
        "appointment_id": str(uuid.uuid4()),
        "project_id": project_id,
        "site_id": site_id,
        "category": "siteSurvey",
        "description": None,
        "valid_for_start": start,
        "valid_for_end": end,
        "related_party": [{"id": "pm-1", "role": "project manager"}],
        "related_place": {"name": "Site A"},
        "related_entity": [],
        "transitions": [],
        "created_by": "pm-1",
    }
    kwargs.update(overrides)
    return repository.insert_appointment(conn, **kwargs)


def test_insert_appointment_pins_initialized_and_roundtrips_jsonb(
    conn: FakeDSQL,
) -> None:
    project_id = _seed_project(conn)
    site_id = _seed_site(conn, project_id, "site-a")
    row = _book(conn, project_id=project_id, site_id=site_id)
    # The status is pinned server-side (R3 — never from client input).
    assert row["status"] == "initialized"
    assert row["customer_project_id"] == project_id
    assert row["site_id"] == site_id
    assert row["created_by"] == "pm-1"
    # The TMF646 opaque parts round-trip as jsonb objects (never filtered on).
    assert row["related_party"] == [{"id": "pm-1", "role": "project manager"}]
    assert row["related_place"] == {"name": "Site A"}
    assert row["related_entity"] == []
    assert row["transitions"] == []
    # The transition timestamps start NULL.
    assert row["confirmed_at"] is None
    assert row["completed_at"] is None
    assert row["failed_at"] is None
    assert row["cancelled_at"] is None


def test_insert_appointment_writes_source_native_explicitly(
    conn: FakeDSQL,
) -> None:
    """m-2589/m-2594 (DSQL-compatible 0115): the ADD COLUMN dropped its
    DEFAULT, so the native insert must carry ``source='native'`` explicitly —
    new rows never rely on the dropped column default (the backfill 0122 only
    covers rows that existed at migration time). The flowback attribution
    columns stay NULL for native rows."""
    project_id = _seed_project(conn)
    row = _book(conn, project_id=project_id)
    assert row["source"] == "native"
    assert row["source_system_id"] is None
    assert row["source_external_ref"] is None


def test_get_appointment_by_id_found_and_missing(conn: FakeDSQL) -> None:
    project_id = _seed_project(conn)
    row = _book(conn, project_id=project_id)
    loaded = repository.get_appointment_by_id(conn, str(row["id"]))
    assert loaded is not None
    assert loaded["id"] == row["id"]
    assert repository.get_appointment_by_id(conn, str(uuid.uuid4())) is None


def test_patch_appointment_guarded_by_status(conn: FakeDSQL) -> None:
    project_id = _seed_project(conn)
    row = _book(conn, project_id=project_id)
    new_start = datetime(2027, 2, 12, 9, 0, tzinfo=UTC)
    new_end = datetime(2027, 2, 12, 11, 0, tzinfo=UTC)
    assert (
        repository.patch_appointment(
            conn,
            appointment_id=str(row["id"]),
            from_status="initialized",
            category="rescheduled",
            description="new window",
            valid_for_start=new_start,
            valid_for_end=new_end,
            related_party=[{"id": "pm-1", "role": "project manager"}],
            related_place={"name": "Site B"},
            related_entity=[{"id": "ent-1", "type": "ticket"}],
        )
        is True
    )
    reloaded = repository.get_appointment_by_id(conn, str(row["id"]))
    assert reloaded is not None
    assert reloaded["status"] == "initialized"  # a reschedule changes no state
    assert reloaded["valid_for_start"] == new_start
    assert reloaded["category"] == "rescheduled"
    assert reloaded["related_place"] == {"name": "Site B"}
    assert reloaded["related_entity"] == [{"id": "ent-1", "type": "ticket"}]
    # The reschedule records no transition (design §4).
    assert reloaded["transitions"] == []

    # The guard: a concurrent transition moved the status first — the guarded
    # UPDATE matches no row and the caller re-validates (the #6 T10 pattern).
    repository.transition_appointment(
        conn,
        appointment_id=str(row["id"]),
        from_status="initialized",
        to_status="confirmed",
        transitions=[],
        transitioned_at=datetime(2027, 2, 11, 8, 0, tzinfo=UTC),
    )
    assert (
        repository.patch_appointment(
            conn,
            appointment_id=str(row["id"]),
            from_status="initialized",  # stale — the row is confirmed now
            category=None,
            description=None,
            valid_for_start=new_start,
            valid_for_end=new_end,
            related_party=[],
            related_place={},
            related_entity=[],
        )
        is False
    )


def test_transition_appointment_sets_status_timestamp_and_log(conn: FakeDSQL) -> None:
    project_id = _seed_project(conn)
    row = _book(conn, project_id=project_id)
    at = datetime(2027, 2, 11, 8, 0, tzinfo=UTC)
    entry = {
        "from": "initialized",
        "to": "confirmed",
        "at": at.isoformat(),
        "by": "pm-1",
    }
    assert (
        repository.transition_appointment(
            conn,
            appointment_id=str(row["id"]),
            from_status="initialized",
            to_status="confirmed",
            transitions=[entry],
            transitioned_at=at,
        )
        is True
    )
    reloaded = repository.get_appointment_by_id(conn, str(row["id"]))
    assert reloaded is not None
    assert reloaded["status"] == "confirmed"
    assert reloaded["confirmed_at"] == at
    assert reloaded["transitions"] == [entry]
    # The other timestamps stay NULL.
    assert reloaded["completed_at"] is None
    assert reloaded["cancelled_at"] is None

    # confirmed → completed: the completed_at column is set, confirmed_at kept.
    at2 = datetime(2027, 2, 12, 12, 0, tzinfo=UTC)
    entry2 = {
        "from": "confirmed",
        "to": "completed",
        "at": at2.isoformat(),
        "by": "pm-1",
    }
    assert (
        repository.transition_appointment(
            conn,
            appointment_id=str(row["id"]),
            from_status="confirmed",
            to_status="completed",
            transitions=[entry, entry2],
            transitioned_at=at2,
        )
        is True
    )
    reloaded = repository.get_appointment_by_id(conn, str(row["id"]))
    assert reloaded is not None
    assert reloaded["status"] == "completed"
    assert reloaded["completed_at"] == at2
    assert reloaded["confirmed_at"] == at
    assert reloaded["transitions"] == [entry, entry2]


def test_transition_appointment_guard_loses_when_status_moved(
    conn: FakeDSQL,
) -> None:
    """The OCC guard (design §2 OCC table): a concurrent transition moved the
    status first — the guarded UPDATE matches no row; the caller re-validates
    the state machine against the committed state inside the same
    transaction (a stale command's transition is rejected, never double-applied)."""
    project_id = _seed_project(conn)
    row = _book(conn, project_id=project_id)
    # The row is confirmed now; a stale initialized → completed attempt loses.
    repository.transition_appointment(
        conn,
        appointment_id=str(row["id"]),
        from_status="initialized",
        to_status="confirmed",
        transitions=[],
        transitioned_at=datetime(2027, 2, 11, 8, 0, tzinfo=UTC),
    )
    assert (
        repository.transition_appointment(
            conn,
            appointment_id=str(row["id"]),
            from_status="initialized",  # stale
            to_status="completed",
            transitions=[],
            transitioned_at=datetime(2027, 2, 12, 12, 0, tzinfo=UTC),
        )
        is False
    )
    reloaded = repository.get_appointment_by_id(conn, str(row["id"]))
    assert reloaded is not None
    assert reloaded["status"] == "confirmed"  # unchanged by the stale attempt
    assert reloaded["completed_at"] is None


def test_transition_appointment_rejects_unknown_target(conn: FakeDSQL) -> None:
    project_id = _seed_project(conn)
    row = _book(conn, project_id=project_id)
    with pytest.raises(ValueError, match="no transition timestamp column"):
        repository.transition_appointment(
            conn,
            appointment_id=str(row["id"]),
            from_status="initialized",
            to_status="initialized",  # not a transition target
            transitions=[],
            transitioned_at=datetime(2027, 2, 11, 8, 0, tzinfo=UTC),
        )


def test_upcoming_appointments_exclude_terminal_and_sort_by_window(
    conn: FakeDSQL,
) -> None:
    project_id = _seed_project(conn)
    now = datetime(2027, 2, 10, 0, 0, tzinfo=UTC)
    # A future initialized appointment.
    future = _book(
        conn,
        project_id=project_id,
        start=datetime(2027, 2, 12, 9, 0, tzinfo=UTC),
        end=datetime(2027, 2, 12, 11, 0, tzinfo=UTC),
    )
    # A confirmed appointment with an earlier window (sorts first).
    earlier = _book(
        conn,
        project_id=project_id,
        start=datetime(2027, 2, 11, 9, 0, tzinfo=UTC),
        end=datetime(2027, 2, 11, 11, 0, tzinfo=UTC),
    )
    repository.transition_appointment(
        conn,
        appointment_id=str(earlier["id"]),
        from_status="initialized",
        to_status="confirmed",
        transitions=[],
        transitioned_at=now,
    )
    # A cancelled appointment (terminal — excluded even with a future window).
    cancelled = _book(
        conn,
        project_id=project_id,
        start=datetime(2027, 2, 13, 9, 0, tzinfo=UTC),
        end=datetime(2027, 2, 13, 11, 0, tzinfo=UTC),
    )
    repository.transition_appointment(
        conn,
        appointment_id=str(cancelled["id"]),
        from_status="initialized",
        to_status="cancelled",
        transitions=[],
        transitioned_at=now,
    )
    # A window that already ended (excluded).
    _book(
        conn,
        project_id=project_id,
        start=datetime(2027, 2, 9, 9, 0, tzinfo=UTC),
        end=datetime(2027, 2, 9, 11, 0, tzinfo=UTC),
    )
    # Another project's appointment (excluded by the project scoping).
    other_project = _seed_project(conn, customer="c-2")
    _book(conn, project_id=other_project)

    rows = repository.upcoming_appointments(
        conn, customer_project_id=project_id, now=now
    )
    assert [row["id"] for row in rows] == [str(earlier["id"]), str(future["id"])]
    # The window-start sort is ascending (the typed sort column, 0025).
    assert rows[0]["valid_for_start"] < rows[1]["valid_for_start"]

    # The site filter narrows further.
    site_id = _seed_site(conn, project_id, "site-a")
    _book(conn, project_id=project_id, site_id=site_id)
    rows = repository.upcoming_appointments(
        conn, customer_project_id=project_id, now=now, site_id=site_id
    )
    assert all(row["site_id"] == site_id for row in rows)


def test_list_appointments_filters_paging_and_row_filter(conn: FakeDSQL) -> None:
    project_a = _seed_project(conn, customer="c-1")
    project_b = _seed_project(conn, customer="c-2")
    site_a = _seed_site(conn, project_a, "site-a")
    site_b = _seed_site(conn, project_a, "site-b")
    for i in range(3):
        _book(conn, project_id=project_a, site_id=site_a)
    _book(conn, project_id=project_a, site_id=site_b)
    _book(conn, project_id=project_b)

    total, rows = repository.list_appointments(conn, offset=0, limit=10)
    assert total == 5
    assert len(rows) == 5

    # The project + site filter (the spec's list scenario).
    total, rows = repository.list_appointments(
        conn, offset=0, limit=10, customer_project_id=project_a, site_id=site_a
    )
    assert total == 3
    assert all(row["site_id"] == site_a for row in rows)

    # The status filter.
    total, rows = repository.list_appointments(
        conn, offset=0, limit=10, status="initialized"
    )
    assert total == 5

    # The PM row-filter: only the assigned project's appointments.
    total, rows = repository.list_appointments(
        conn, offset=0, limit=10, project_ids=[project_a]
    )
    assert total == 4
    assert all(row["customer_project_id"] == project_a for row in rows)

    # An empty assignment matches nothing.
    total, rows = repository.list_appointments(conn, offset=0, limit=10, project_ids=[])
    assert total == 0

    # Paging.
    total, rows = repository.list_appointments(conn, offset=2, limit=2)
    assert total == 5
    assert len(rows) == 2


# --------------------------------------------------------------------------
# Status reports (design §2, D5 — insert-only; task 2.2)
# --------------------------------------------------------------------------


def _snapshot() -> dict[str, Any]:
    return {"project": {"id": "p-1", "name": "Acme"}, "sites": []}


def test_insert_status_report_is_insert_only(conn: FakeDSQL) -> None:
    project_id = _seed_project(conn)
    generated_at = datetime(2027, 2, 10, 10, 0, tzinfo=UTC)
    row = repository.insert_status_report(
        conn,
        report_id=str(uuid.uuid4()),
        project_id=project_id,
        generated_at=generated_at,
        snapshot=_snapshot(),
        created_by="pm-1",
    )
    assert row["customer_project_id"] == project_id
    assert row["generated_at"] == generated_at
    assert row["snapshot"] == _snapshot()
    assert row["export_key"] is None  # set only on the first export
    assert row["created_by"] == "pm-1"

    # A second generation is a NEW instance — the old one is never mutated.
    second = repository.insert_status_report(
        conn,
        report_id=str(uuid.uuid4()),
        project_id=project_id,
        generated_at=datetime(2027, 2, 11, 10, 0, tzinfo=UTC),
        snapshot={"project": {"id": "p-1", "name": "Acme (later)"}},
        created_by="pm-1",
    )
    assert second["id"] != row["id"]
    first_loaded = repository.get_status_report_by_id(conn, str(row["id"]))
    assert first_loaded is not None
    assert first_loaded["snapshot"] == _snapshot()  # t1 unchanged


def test_get_status_report_by_id_found_and_missing(conn: FakeDSQL) -> None:
    project_id = _seed_project(conn)
    row = repository.insert_status_report(
        conn,
        report_id=str(uuid.uuid4()),
        project_id=project_id,
        generated_at=datetime(2027, 2, 10, 10, 0, tzinfo=UTC),
        snapshot=_snapshot(),
        created_by="pm-1",
    )
    assert repository.get_status_report_by_id(conn, str(row["id"])) is not None
    assert repository.get_status_report_by_id(conn, str(uuid.uuid4())) is None


def test_set_report_export_key_is_conditional_and_effect_free(
    conn: FakeDSQL,
) -> None:
    project_id = _seed_project(conn)
    row = repository.insert_status_report(
        conn,
        report_id=str(uuid.uuid4()),
        project_id=project_id,
        generated_at=datetime(2027, 2, 10, 10, 0, tzinfo=UTC),
        snapshot=_snapshot(),
        created_by="pm-1",
    )
    report_id = str(row["id"])
    key = f"project-reports/{project_id}/{report_id}.pdf"

    # The first export sets the key.
    assert (
        repository.set_report_export_key(conn, report_id=report_id, export_key=key)
        is True
    )
    loaded = repository.get_status_report_by_id(conn, report_id)
    assert loaded is not None
    assert loaded["export_key"] == key

    # A re-export with the SAME server-generated key matches (idempotent —
    # the conditional UPDATE is effect-free by construction).
    assert (
        repository.set_report_export_key(conn, report_id=report_id, export_key=key)
        is True
    )
    loaded = repository.get_status_report_by_id(conn, report_id)
    assert loaded is not None
    assert loaded["export_key"] == key

    # A DIFFERENT key never overwrites (the key is server-generated; a
    # mismatch means something is wrong — the write is refused).
    assert (
        repository.set_report_export_key(
            conn, report_id=report_id, export_key="project-reports/other/other.pdf"
        )
        is False
    )
    loaded = repository.get_status_report_by_id(conn, report_id)
    assert loaded is not None
    assert loaded["export_key"] == key

    # An unknown id matches no row.
    assert (
        repository.set_report_export_key(
            conn, report_id=str(uuid.uuid4()), export_key=key
        )
        is False
    )


def test_list_status_reports_newest_first_and_row_filter(conn: FakeDSQL) -> None:
    project_a = _seed_project(conn, customer="c-1")
    project_b = _seed_project(conn, customer="c-2")
    for day in (10, 11, 12):
        repository.insert_status_report(
            conn,
            report_id=str(uuid.uuid4()),
            project_id=project_a,
            generated_at=datetime(2027, 2, day, 10, 0, tzinfo=UTC),
            snapshot=_snapshot(),
            created_by="pm-1",
        )
    repository.insert_status_report(
        conn,
        report_id=str(uuid.uuid4()),
        project_id=project_b,
        generated_at=datetime(2027, 2, 13, 10, 0, tzinfo=UTC),
        snapshot=_snapshot(),
        created_by="pm-1",
    )

    total, rows = repository.list_status_reports(conn, offset=0, limit=10)
    assert total == 4
    # Newest first (the generated_at DESC order — index 0028 backward scan).
    assert next(row["customer_project_id"] for row in rows) == project_b
    stamps = [row["generated_at"] for row in rows]
    assert stamps == sorted(stamps, reverse=True)

    # The project filter.
    total, rows = repository.list_status_reports(
        conn, offset=0, limit=10, customer_project_id=project_a
    )
    assert total == 3

    # The PM row-filter.
    total, rows = repository.list_status_reports(
        conn, offset=0, limit=10, project_ids=[project_a]
    )
    assert total == 3
    assert all(row["customer_project_id"] == project_a for row in rows)


# --------------------------------------------------------------------------
# T4 extension: the new tables' filters/paging/ids are bound parameters
# --------------------------------------------------------------------------


def test_new_tables_never_interpolate_user_values(conn: FakeDSQL) -> None:
    """The injection guard (T4) extended to the new tables: every filter,
    paging and id value travels as a bound parameter."""
    _seed_project(conn)
    evil = "c-1' OR '1'='1"
    repository.list_appointments(
        conn,
        offset=0,
        limit=10,
        customer_project_id=evil,
        site_id=evil,
        status=evil,
        project_ids=[evil, "x' UNION SELECT * FROM project_ra_item; --"],
    )
    repository.list_status_reports(
        conn, offset=0, limit=10, customer_project_id=evil, project_ids=[evil]
    )
    repository.upcoming_appointments(
        conn, customer_project_id=evil, now=datetime.now(UTC)
    )
    repository.jeopardy_rollup_inputs(conn, project_id=evil)
    repository.get_appointment_by_id(conn, evil)
    repository.get_status_report_by_id(conn, evil)
    repository.set_report_export_key(conn, report_id=evil, export_key=evil)
    for sql, params in conn.executed:
        lowered = sql.lower()
        assert "or '1'='1" not in lowered
        assert "union select" not in lowered
        if params:
            for value in params:
                if isinstance(value, str) and ("union" in value or "or '1'" in value):
                    assert value not in sql


# --------------------------------------------------------------------------
# composed-statement goldens (design §E.3; task 3.9)
# --------------------------------------------------------------------------

#: The pre-migration SQL text captured from the fake's ``executed`` log: each
#: paged collection's count statement followed by its page statement. Exact
#: equality proves the ``_paged_query`` migration (``count_from`` +
#: ``select_from(..., limit_offset=True)``) regenerated the statements
#: byte-identically, and pins the literal ORDER BY terms (``"created_at"``,
#: ``"due_date"``, ``"generated_at DESC"``, ``"valid_for_start"``, ...).
_PAGED_COLLECTION_GOLDENS: tuple[
    tuple[Callable[[FakeDSQL], object], str, str],
    ...,
] = (
    (
        repository.list_projects,
        "SELECT COUNT(*) FROM project_customer_project",
        (
            "SELECT id, customer_external_id, name, description, state, source, "
            "created_at, updated_at, owner_user_id, owner_group_id, "
            "execution_readiness "
            "FROM project_customer_project ORDER BY created_at "
            "LIMIT %s OFFSET %s"
        ),
    ),
    (
        repository.list_sites,
        "SELECT COUNT(*) FROM project_site",
        (
            "SELECT id, customer_project_id, site_code, site_name, place_ref, "
            "rolled_up_status, requested_date, committed_date, "
            "computed_forecast_date, actual_date, sla_basis_date, "
            "sla_basis_source, site_lead_time_days, derived_status, "
            "created_at, updated_at "
            "FROM project_site ORDER BY created_at LIMIT %s OFFSET %s"
        ),
    ),
    (
        repository.list_milestones,
        "SELECT COUNT(*) FROM project_milestone",
        (
            "SELECT id, customer_project_id, order_project_id, name, due_date, "
            "state, jeopardy, jeopardy_reason, achieved_at, requested_date, "
            "committed_date, computed_forecast_date, actual_date, "
            "sla_basis_date, sla_basis_source, derived_status, "
            "forecast_override_date, forecast_override_reason, "
            "forecast_override_actor, forecast_override_at, created_at, "
            "updated_at FROM project_milestone ORDER BY due_date "
            "LIMIT %s OFFSET %s"
        ),
    ),
    (
        repository.list_ra_items,
        "SELECT COUNT(*) FROM project_ra_item",
        (
            "SELECT id, customer_project_id, site_id, ra_type, title, "
            "description, owner, status, due_date, transitions, created_by, "
            "created_at, updated_at FROM project_ra_item ORDER BY created_at "
            "LIMIT %s OFFSET %s"
        ),
    ),
    (
        repository.list_tasks,
        "SELECT COUNT(*) FROM project_task",
        (
            "SELECT id, customer_project_id, site_id, title, description, owner, "
            "status, due_date, transitions, created_by, created_at, updated_at "
            "FROM project_task ORDER BY created_at LIMIT %s OFFSET %s"
        ),
    ),
    (
        repository.list_appointments,
        "SELECT COUNT(*) FROM project_appointment",
        (
            "SELECT id, customer_project_id, site_id, category, description, "
            "status, valid_for_start, valid_for_end, related_party, "
            "related_place, related_entity, transitions, confirmed_at, "
            "completed_at, failed_at, cancelled_at, created_by, created_at, "
            "updated_at, source, source_system_id, source_external_ref "
            "FROM project_appointment ORDER BY valid_for_start "
            "LIMIT %s OFFSET %s"
        ),
    ),
    (
        repository.list_status_reports,
        "SELECT COUNT(*) FROM project_status_report",
        (
            "SELECT id, customer_project_id, generated_at, snapshot, export_key, "
            "created_by, created_at FROM project_status_report "
            "ORDER BY generated_at DESC LIMIT %s OFFSET %s"
        ),
    ),
    (
        repository.list_audit_records,
        "SELECT COUNT(*) FROM project_audit_record",
        (
            "SELECT id, entity_type, entity_id, order_id, action, actor_id, "
            "actor_type, correlation_id, old_values, new_values, context, "
            "recorded_at FROM project_audit_record "
            "ORDER BY recorded_at DESC LIMIT %s OFFSET %s"
        ),
    ),
    (
        repository.list_documents,
        "SELECT COUNT(*) FROM project_document",
        (
            "SELECT id, name, name_key, description, document_type, "
            "customer_project_id, site_id, order_id, scope_key, current_version, "
            "created_by, created_at, last_updated FROM project_document "
            "ORDER BY created_at, id LIMIT %s OFFSET %s"
        ),
    ),
    (
        repository.list_document_requirements,
        "SELECT COUNT(*) FROM project_document_requirement",
        (
            "SELECT id, product_specification_ref, document_type, enabled, "
            "created_at FROM project_document_requirement "
            "ORDER BY product_specification_ref, document_type "
            "LIMIT %s OFFSET %s"
        ),
    ),
    (
        repository.list_notes,
        "SELECT COUNT(*) FROM project_note",
        (
            "SELECT id, text, customer_project_id, site_id, order_id, author, "
            "created_at FROM project_note "
            "ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s"
        ),
    ),
)


def test_paged_collections_compose_the_captured_sql_byte_identical(
    conn: FakeDSQL,
) -> None:
    """Byte-identity proof (§E.3): every paged collection's count and page
    statements equal the text captured before the migration — including each
    literal ORDER BY term validated through the ``order_by`` composition."""
    for call, expected_count, expected_page in _PAGED_COLLECTION_GOLDENS:
        conn.executed.clear()
        call(conn)
        assert [sql for sql, _ in conn.executed] == [expected_count, expected_page]


def test_paged_query_where_fragments_join_byte_identically(conn: FakeDSQL) -> None:
    """The ``where`` fragments still join with ``AND`` inside the composers."""
    repository.list_projects(
        conn,
        customer_external_id="c-1",
        state="active",
        row_filter=["c-1"],
    )
    assert [sql for sql, _ in conn.executed] == [
        (
            "SELECT COUNT(*) FROM project_customer_project WHERE "
            "customer_external_id = %s AND state = %s "
            "AND customer_external_id = ANY(%s)"
        ),
        (
            "SELECT id, customer_external_id, name, description, state, source, "
            "created_at, updated_at, owner_user_id, owner_group_id, "
            "execution_readiness "
            "FROM project_customer_project WHERE customer_external_id = %s AND "
            "state = %s AND customer_external_id = ANY(%s) "
            "ORDER BY created_at LIMIT %s OFFSET %s"
        ),
    ]


@pytest.mark.parametrize(
    "bad_term",
    ["1=1", "created_at; DROP TABLE x", "created_at DESC; --"],
)
def test_paged_query_rejects_hostile_order_by_term(
    conn: FakeDSQL, bad_term: str
) -> None:
    """Threat-model E-1: an ORDER BY term is validated fail-closed at
    composition time (``order_by_clause``) — a dynamic term can no longer
    compose, nothing executes, and the rejected value is never echoed."""
    with pytest.raises(ValueError) as exc_info:
        repository._paged_query(
            conn,
            table="project_customer_project",
            columns=repository._PROJECT_COLUMNS,
            where=[],
            params=[],
            order_by=(bad_term,),
            offset=0,
            limit=10,
        )
    assert bad_term not in str(exc_info.value)
    assert conn.executed == []


def test_insert_statements_compose_the_captured_sql_byte_identical() -> None:
    """Byte-identity proof (§E.1(e) / §E.3): the two INSERT statements
    composed via ``insert_into`` equal the captured text exactly (11 columns ↔
    11 placeholders each)."""
    assert repository._INSERT_RA_ITEM == (
        "INSERT INTO project_ra_item "
        "(id, customer_project_id, site_id, ra_type, title, description, "
        "owner, status, due_date, transitions, created_by) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
    )
    assert repository._INSERT_TASK == (
        "INSERT INTO project_task "
        "(id, customer_project_id, site_id, title, description, owner, "
        "status, due_date, transitions, created_by) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
    )


def test_update_site_fields_composes_the_captured_sql_byte_identical(
    conn: FakeDSQL,
) -> None:
    """Byte-identity proof (§E.1(c) / §E.3): the dynamic site patch went through
    ``update_from`` and keeps its exact statement text."""
    site_id = str(uuid.uuid4())
    conn.seed(
        "project_site",
        [
            {
                "id": site_id,
                "customer_project_id": "p-1",
                "site_code": "site-a",
                "site_name": "Site A",
                "place_ref": {},
                "rolled_up_status": "pending",
                "created_at": datetime.now(UTC),
                "updated_at": datetime.now(UTC),
            }
        ],
    )
    repository.update_site_fields(
        conn,
        site_id=site_id,
        site_name="Site A",
        place_ref={"code": "site-a"},
        rolled_up_status="green",
    )
    assert [sql for sql, _ in conn.executed] == [
        (
            "UPDATE project_site SET site_name = %s, place_ref = %s, "
            "rolled_up_status = %s, updated_at = now() WHERE id = %s"
        ),
    ]


def test_upcoming_appointments_composes_the_captured_sql_byte_identical(
    conn: FakeDSQL,
) -> None:
    """Byte-identity proof (§E.3): the upcoming-appointment query keeps its
    exact text (validated ``WHERE`` fragments and ``ORDER BY valid_for_start``,
    LIMIT-only tail)."""
    repository.upcoming_appointments(
        conn,
        customer_project_id="p-1",
        now=datetime(2027, 2, 10, tzinfo=UTC),
        site_id="site-a",
    )
    assert [sql for sql, _ in conn.executed] == [
        (
            "SELECT id, customer_project_id, site_id, category, description, "
            "status, valid_for_start, valid_for_end, related_party, "
            "related_place, related_entity, transitions, confirmed_at, "
            "completed_at, failed_at, cancelled_at, created_by, created_at, "
            "updated_at, source, source_system_id, source_external_ref "
            "FROM project_appointment WHERE customer_project_id = %s AND "
            "status = ANY(%s) AND site_id = %s AND valid_for_end >= %s "
            "ORDER BY valid_for_start LIMIT %s"
        ),
    ]


# --------------------------------------------------------------------------
# add-four-date-model (task 4.3): typed four-date / derived-status /
# override columns — round-trip coverage, nullable legacy rows and the
# parameterized closed-enum derived-status filter
# --------------------------------------------------------------------------

_SNAPSHOT_ACCEPTANCE = datetime(2027, 1, 15, 0, 0, tzinfo=UTC)
_SNAPSHOT_REQUESTED = datetime(2027, 3, 31, 0, 0, tzinfo=UTC)
_SNAPSHOT_EXPECTED = datetime(2027, 2, 20, 0, 0, tzinfo=UTC)
_LEGACY_TIMESTAMP = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
_ORDER_DEPENDENCIES = [
    {"itemId": "oi-a", "dependsOnItemId": "oi-b", "relationshipType": "reliesOn"}
]
_FOUR_DATE_ITEM_COLUMNS = (
    "requested_date",
    "committed_date",
    "computed_forecast_date",
    "actual_date",
    "sla_basis_date",
    "sla_basis_source",
    "derived_status",
    "forecast_override_date",
    "forecast_override_reason",
    "forecast_override_actor",
    "forecast_override_at",
)
_FOUR_DATE_SITE_COLUMNS = (
    "requested_date",
    "committed_date",
    "computed_forecast_date",
    "actual_date",
    "sla_basis_date",
    "sla_basis_source",
    "site_lead_time_days",
    "derived_status",
)


def _seed_order(conn: FakeDSQL, order_id: str = "po-1") -> dict[str, Any]:
    project_id = _seed_project(conn)
    order, _ = repository.find_or_create_order(
        conn,
        project_id=project_id,
        order_id=order_id,
        order_state="acknowledged",
        requested_completion_date=_SNAPSHOT_REQUESTED,
    )
    return order


def test_order_snapshot_roundtrip_covers_new_columns_and_legacy_nulls(
    conn: FakeDSQL,
) -> None:
    order = _seed_order(conn)
    order_row_id = str(order["id"])
    # New columns are nullable with no DEFAULT (DSQL): a fresh row starts NULL.
    assert order["acceptance_date"] is None
    assert order["lead_time_days"] is None
    assert order["expected_completion_date"] is None
    assert order["product_dependencies"] is None

    repository.update_order_snapshot(
        conn,
        order_project_id=order_row_id,
        acceptance_date=_SNAPSHOT_ACCEPTANCE,
        lead_time_days=14,
        expected_completion_date=_SNAPSHOT_EXPECTED,
        product_dependencies=_ORDER_DEPENDENCIES,
    )
    repository.update_order_dates(
        conn,
        order_project_id=order_row_id,
        requested_completion_date=_SNAPSHOT_REQUESTED,
        expected_completion_date=_SNAPSHOT_EXPECTED,
    )
    loaded = repository.get_order_by_order_id(conn, "po-1")
    assert loaded is not None
    assert loaded["acceptance_date"] == _SNAPSHOT_ACCEPTANCE
    assert loaded["lead_time_days"] == 14
    assert loaded["expected_completion_date"] == _SNAPSHOT_EXPECTED
    assert loaded["product_dependencies"] == _ORDER_DEPENDENCIES
    assert loaded["requested_completion_date"] == _SNAPSHOT_REQUESTED

    # A legacy (pre-migration) row lacking the new keys reads NULL for each.
    conn.seed(
        "project_order",
        [
            {
                "id": str(uuid.uuid4()),
                "customer_project_id": order["customer_project_id"],
                "order_id": "po-legacy",
                "order_state": "inProgress",
                "requested_completion_date": _SNAPSHOT_REQUESTED,
                "created_at": _LEGACY_TIMESTAMP,
                "updated_at": _LEGACY_TIMESTAMP,
            }
        ],
    )
    legacy = repository.get_order_by_order_id(conn, "po-legacy")
    assert legacy is not None
    assert legacy["acceptance_date"] is None
    assert legacy["lead_time_days"] is None
    assert legacy["expected_completion_date"] is None
    assert legacy["product_dependencies"] is None


def test_order_item_four_dates_and_override_roundtrip_and_legacy_nulls(
    conn: FakeDSQL,
) -> None:
    order = _seed_order(conn)
    order_row_id = str(order["id"])
    item, _ = repository.find_or_create_order_item(
        conn, order_project_id=order_row_id, order_item_id="oi-a", state="inProgress"
    )
    item_id = str(item["id"])
    # The nullable new columns start NULL.
    for column in _FOUR_DATE_ITEM_COLUMNS:
        assert item[column] is None

    computed = datetime(2027, 1, 29, 0, 0, tzinfo=UTC)
    actual = datetime(2027, 2, 10, 0, 0, tzinfo=UTC)
    repository.update_order_item_four_dates(
        conn,
        item_id=item_id,
        requested_date=_SNAPSHOT_REQUESTED,
        committed_date=_SNAPSHOT_EXPECTED,
        computed_forecast_date=computed,
        actual_date=actual,
        sla_basis_date=_SNAPSHOT_EXPECTED,
        sla_basis_source="committed",
        derived_status="atRisk",
    )
    override_date = datetime(2027, 2, 5, 0, 0, tzinfo=UTC)
    override_at = datetime(2027, 2, 5, 12, 0, tzinfo=UTC)
    repository.update_order_item_forecast_override(
        conn,
        item_id=item_id,
        forecast_override_date=override_date,
        forecast_override_reason="vendor confirmed earlier delivery",
        forecast_override_actor="pm-1",
        forecast_override_at=override_at,
    )
    loaded = repository.get_order_item(
        conn, order_project_id=order_row_id, order_item_id="oi-a"
    )
    assert loaded is not None
    assert loaded["requested_date"] == _SNAPSHOT_REQUESTED
    assert loaded["committed_date"] == _SNAPSHOT_EXPECTED
    assert loaded["computed_forecast_date"] == computed
    assert loaded["actual_date"] == actual
    assert loaded["sla_basis_date"] == _SNAPSHOT_EXPECTED
    assert loaded["sla_basis_source"] == "committed"
    assert loaded["derived_status"] == "atRisk"
    assert loaded["forecast_override_date"] == override_date
    assert loaded["forecast_override_reason"] == "vendor confirmed earlier delivery"
    assert loaded["forecast_override_actor"] == "pm-1"
    assert loaded["forecast_override_at"] == override_at

    # The list read carries the same columns.
    items = repository.get_order_items(conn, order_row_id)
    assert len(items) == 1
    assert items[0]["derived_status"] == "atRisk"
    assert items[0]["computed_forecast_date"] == computed

    # Clearing sets all four override columns back to NULL and preserves the
    # stored computed forecast.
    repository.update_order_item_forecast_override(
        conn,
        item_id=item_id,
        forecast_override_date=None,
        forecast_override_reason=None,
        forecast_override_actor=None,
        forecast_override_at=None,
    )
    cleared = repository.get_order_item(
        conn, order_project_id=order_row_id, order_item_id="oi-a"
    )
    assert cleared is not None
    assert cleared["forecast_override_date"] is None
    assert cleared["forecast_override_reason"] is None
    assert cleared["forecast_override_actor"] is None
    assert cleared["forecast_override_at"] is None
    assert cleared["computed_forecast_date"] == computed

    # A legacy row lacking the new keys reads NULL for each of them.
    conn.seed(
        "project_order_item",
        [
            {
                "id": str(uuid.uuid4()),
                "order_project_id": order_row_id,
                "order_item_id": "oi-legacy",
                "state": "inProgress",
                "jeopardy": False,
                "jeopardy_reason": None,
                "created_at": _LEGACY_TIMESTAMP,
                "updated_at": _LEGACY_TIMESTAMP,
            }
        ],
    )
    legacy = repository.get_order_item(
        conn, order_project_id=order_row_id, order_item_id="oi-legacy"
    )
    assert legacy is not None
    for column in _FOUR_DATE_ITEM_COLUMNS:
        assert legacy[column] is None


def test_milestone_four_dates_keep_due_and_achieved_aliases_and_override(
    conn: FakeDSQL,
) -> None:
    project_id = _seed_project(conn)
    order, _ = repository.find_or_create_order(
        conn,
        project_id=project_id,
        order_id="po-1",
        order_state="acknowledged",
        requested_completion_date=_SNAPSHOT_REQUESTED,
    )
    milestone, _ = repository.find_or_create_milestone(
        conn,
        project_id=project_id,
        order_project_id=str(order["id"]),
        name="Order completion",
        due_date=_SNAPSHOT_REQUESTED,
    )
    milestone_id = str(milestone["id"])
    # due_date and requested_date start in lockstep; the other new columns
    # start NULL.
    assert milestone["due_date"] == _SNAPSHOT_REQUESTED
    assert milestone["requested_date"] == _SNAPSHOT_REQUESTED
    for column in _FOUR_DATE_ITEM_COLUMNS:
        if column != "requested_date":
            assert milestone[column] is None

    moved_due = datetime(2027, 4, 30, 0, 0, tzinfo=UTC)
    repository.update_milestone_due_date(
        conn, milestone_id=milestone_id, due_date=moved_due
    )
    after_due = repository.get_milestone_by_id(conn, milestone_id)
    assert after_due is not None
    assert after_due["due_date"] == moved_due
    assert after_due["requested_date"] == moved_due

    actual = datetime(2027, 2, 10, 0, 0, tzinfo=UTC)
    assert (
        repository.update_milestone_achieved(
            conn, milestone_id=milestone_id, achieved_at=actual
        )
        is True
    )
    after_achieved = repository.get_milestone_by_id(conn, milestone_id)
    assert after_achieved is not None
    assert after_achieved["state"] == "achieved"
    assert after_achieved["achieved_at"] == actual
    assert after_achieved["actual_date"] == actual

    computed = datetime(2027, 2, 25, 0, 0, tzinfo=UTC)
    repository.update_milestone_four_dates(
        conn,
        milestone_id=milestone_id,
        requested_date=moved_due,
        committed_date=_SNAPSHOT_EXPECTED,
        computed_forecast_date=computed,
        actual_date=actual,
        sla_basis_date=_SNAPSHOT_EXPECTED,
        sla_basis_source="committed",
        derived_status="atRisk",
    )
    loaded = repository.get_milestone_by_id(conn, milestone_id)
    assert loaded is not None
    assert loaded["requested_date"] == moved_due
    assert loaded["due_date"] == moved_due
    assert loaded["committed_date"] == _SNAPSHOT_EXPECTED
    assert loaded["computed_forecast_date"] == computed
    assert loaded["actual_date"] == actual
    assert loaded["achieved_at"] == actual
    assert loaded["sla_basis_date"] == _SNAPSHOT_EXPECTED
    assert loaded["sla_basis_source"] == "committed"
    assert loaded["derived_status"] == "atRisk"

    override_date = datetime(2027, 2, 5, 0, 0, tzinfo=UTC)
    override_at = datetime(2027, 2, 5, 12, 0, tzinfo=UTC)
    repository.update_milestone_forecast_override(
        conn,
        milestone_id=milestone_id,
        forecast_override_date=override_date,
        forecast_override_reason="vendor confirmed earlier delivery",
        forecast_override_actor="pm-1",
        forecast_override_at=override_at,
    )
    overridden = repository.get_milestone_by_id(conn, milestone_id)
    assert overridden is not None
    assert overridden["forecast_override_date"] == override_date
    assert overridden["forecast_override_reason"] == "vendor confirmed earlier delivery"
    assert overridden["forecast_override_actor"] == "pm-1"
    assert overridden["forecast_override_at"] == override_at
    assert overridden["computed_forecast_date"] == computed

    repository.update_milestone_forecast_override(
        conn,
        milestone_id=milestone_id,
        forecast_override_date=None,
        forecast_override_reason=None,
        forecast_override_actor=None,
        forecast_override_at=None,
    )
    cleared = repository.get_milestone_by_id(conn, milestone_id)
    assert cleared is not None
    assert cleared["forecast_override_date"] is None
    assert cleared["forecast_override_reason"] is None
    assert cleared["forecast_override_actor"] is None
    assert cleared["forecast_override_at"] is None
    assert cleared["computed_forecast_date"] == computed

    # The milestone list read carries the same columns.
    total, rows = repository.list_milestones(conn, customer_project_id=project_id)
    assert total == 1
    assert rows[0]["requested_date"] == moved_due
    assert rows[0]["derived_status"] == "atRisk"

    # A legacy row lacking the new keys reads NULL for each of them.
    legacy_id = str(uuid.uuid4())
    conn.seed(
        "project_milestone",
        [
            {
                "id": legacy_id,
                "customer_project_id": project_id,
                "order_project_id": str(order["id"]),
                "name": "Legacy milestone",
                "due_date": _SNAPSHOT_REQUESTED,
                "state": "pending",
                "jeopardy": False,
                "jeopardy_reason": None,
                "achieved_at": None,
                "created_at": _LEGACY_TIMESTAMP,
                "updated_at": _LEGACY_TIMESTAMP,
            }
        ],
    )
    legacy = repository.get_milestone_by_id(conn, legacy_id)
    assert legacy is not None
    for column in _FOUR_DATE_ITEM_COLUMNS:
        assert legacy[column] is None


def test_site_four_dates_roundtrip_and_legacy_nulls(conn: FakeDSQL) -> None:
    project_id = _seed_project(conn)
    site_id = _seed_site(conn, project_id, "site-a")
    site = repository.get_site_by_id(conn, site_id)
    assert site is not None
    for column in _FOUR_DATE_SITE_COLUMNS:
        assert site[column] is None

    computed = datetime(2027, 3, 6, 0, 0, tzinfo=UTC)
    actual = datetime(2027, 2, 10, 0, 0, tzinfo=UTC)
    repository.update_site_four_dates(
        conn,
        site_id=site_id,
        requested_date=_SNAPSHOT_REQUESTED,
        committed_date=_SNAPSHOT_EXPECTED,
        computed_forecast_date=computed,
        actual_date=actual,
        sla_basis_date=_SNAPSHOT_EXPECTED,
        sla_basis_source="committed",
        site_lead_time_days=28,
        derived_status="overdue",
    )
    loaded = repository.get_site_by_id(conn, site_id)
    assert loaded is not None
    assert loaded["requested_date"] == _SNAPSHOT_REQUESTED
    assert loaded["committed_date"] == _SNAPSHOT_EXPECTED
    assert loaded["computed_forecast_date"] == computed
    assert loaded["actual_date"] == actual
    assert loaded["sla_basis_date"] == _SNAPSHOT_EXPECTED
    assert loaded["sla_basis_source"] == "committed"
    assert loaded["site_lead_time_days"] == 28
    assert loaded["derived_status"] == "overdue"

    # The collection read carries the same columns.
    total, rows = repository.list_sites(conn, customer_project_id=project_id)
    assert total == 1
    assert rows[0]["derived_status"] == "overdue"
    assert rows[0]["site_lead_time_days"] == 28

    # A legacy row lacking the new keys reads NULL for each of them.
    legacy_id = str(uuid.uuid4())
    conn.seed(
        "project_site",
        [
            {
                "id": legacy_id,
                "customer_project_id": project_id,
                "site_code": "legacy",
                "site_name": "Legacy site",
                "place_ref": {},
                "rolled_up_status": "pending",
                "created_at": _LEGACY_TIMESTAMP,
                "updated_at": _LEGACY_TIMESTAMP,
            }
        ],
    )
    legacy = repository.get_site_by_id(conn, legacy_id)
    assert legacy is not None
    for column in _FOUR_DATE_SITE_COLUMNS:
        assert legacy[column] is None


def test_list_milestones_derived_status_filter_is_parameterized_and_closed(
    conn: FakeDSQL,
) -> None:
    project_id = _seed_project(conn)
    order_a, _ = repository.find_or_create_order(
        conn,
        project_id=project_id,
        order_id="po-1",
        order_state="acknowledged",
        requested_completion_date=_SNAPSHOT_REQUESTED,
    )
    order_b, _ = repository.find_or_create_order(
        conn,
        project_id=project_id,
        order_id="po-2",
        order_state="acknowledged",
        requested_completion_date=_SNAPSHOT_REQUESTED,
    )
    ms_at_risk, _ = repository.find_or_create_milestone(
        conn,
        project_id=project_id,
        order_project_id=str(order_a["id"]),
        name="Order completion",
        due_date=_SNAPSHOT_REQUESTED,
    )
    ms_on_track, _ = repository.find_or_create_milestone(
        conn,
        project_id=project_id,
        order_project_id=str(order_b["id"]),
        name="Order completion",
        due_date=_SNAPSHOT_REQUESTED,
    )
    repository.update_milestone_four_dates(
        conn,
        milestone_id=str(ms_at_risk["id"]),
        requested_date=_SNAPSHOT_REQUESTED,
        committed_date=None,
        computed_forecast_date=datetime(2027, 2, 25, 0, 0, tzinfo=UTC),
        actual_date=None,
        sla_basis_date=datetime(2027, 2, 20, 0, 0, tzinfo=UTC),
        sla_basis_source="committed",
        derived_status="atRisk",
    )
    repository.update_milestone_four_dates(
        conn,
        milestone_id=str(ms_on_track["id"]),
        requested_date=_SNAPSHOT_REQUESTED,
        committed_date=None,
        computed_forecast_date=datetime(2027, 2, 18, 0, 0, tzinfo=UTC),
        actual_date=None,
        sla_basis_date=datetime(2027, 2, 20, 0, 0, tzinfo=UTC),
        sla_basis_source="committed",
        derived_status="onTrack",
    )

    before = len(conn.executed)
    total, rows = repository.list_milestones(
        conn,
        offset=0,
        limit=10,
        customer_project_id=project_id,
        derived_status="atRisk",
    )
    assert total == 1
    assert len(rows) == 1
    assert rows[0]["id"] == ms_at_risk["id"]
    assert rows[0]["derived_status"] == "atRisk"

    statements = conn.executed[before:]
    assert statements
    for sql, params in statements:
        assert "derived_status = %s" in sql
        # The filter value travels as a bound parameter, never in the SQL.
        assert "atRisk" not in sql
        assert params is not None
        assert "atRisk" in params

    # The filter is a closed enum: an unknown value is refused before any SQL.
    before_invalid = len(conn.executed)
    with pytest.raises(ValueError, match="derived_status"):
        repository.list_milestones(conn, derived_status="bogus")
    assert len(conn.executed) == before_invalid
    assert repository.PROJECT_DERIVED_STATUSES == frozenset(
        {
            "complete",
            "cancelled",
            "rejected",
            "jeopardyHeld",
            "overdue",
            "atRisk",
            "onTrack",
        }
    )


def test_four_date_update_helpers_bind_every_value_as_parameter(
    conn: FakeDSQL,
) -> None:
    order = _seed_order(conn)
    order_row_id = str(order["id"])
    project_id = str(order["customer_project_id"])
    item, _ = repository.find_or_create_order_item(
        conn, order_project_id=order_row_id, order_item_id="oi-a", state="inProgress"
    )
    site_id = _seed_site(conn, project_id, "site-a")
    milestone, _ = repository.find_or_create_milestone(
        conn,
        project_id=project_id,
        order_project_id=order_row_id,
        name="Order completion",
        due_date=_SNAPSHOT_REQUESTED,
    )
    evil = "x' OR '1'='1; DROP TABLE project_milestone; --"
    repository.update_order_item_forecast_override(
        conn,
        item_id=str(item["id"]),
        forecast_override_date=None,
        forecast_override_reason=evil,
        forecast_override_actor=evil,
        forecast_override_at=None,
    )
    repository.update_milestone_forecast_override(
        conn,
        milestone_id=str(milestone["id"]),
        forecast_override_date=None,
        forecast_override_reason=evil,
        forecast_override_actor=evil,
        forecast_override_at=None,
    )
    repository.update_site_four_dates(
        conn,
        site_id=site_id,
        requested_date=_SNAPSHOT_REQUESTED,
        committed_date=None,
        computed_forecast_date=None,
        actual_date=None,
        sla_basis_date=None,
        sla_basis_source=evil,
        site_lead_time_days=14,
        derived_status=evil,
    )
    repository.update_order_snapshot(
        conn,
        order_project_id=order_row_id,
        acceptance_date=None,
        lead_time_days=14,
        expected_completion_date=None,
        product_dependencies=[{"itemId": evil}],
    )
    for sql, params in conn.executed:
        lowered = sql.lower()
        assert "or '1'='1" not in lowered
        assert "drop table" not in lowered
        if params:
            for value in params:
                if isinstance(value, str) and "drop table" in value.lower():
                    assert value not in sql


# --------------------------------------------------------------------------
# assign-projects-through-user-groups (task 4.1): the ownership data layer —
# owner_group_id columns, the one-owner conditional updates, the history and
# rule SQL, the group queue, the ownerGroupId filter and the eligible-target
# SQL (design › Data model › Repository and domain SQL; ADR-0053)
# --------------------------------------------------------------------------

_CLAIM_UPDATE_GOLDEN = (
    "UPDATE project_customer_project SET owner_user_id = %s, "
    "owner_group_id = NULL, updated_at = now() "
    "WHERE id = %s AND owner_user_id IS NULL "
    "AND (owner_group_id IS NULL OR owner_group_id = ANY(%s))"
)
_ASSIGN_PERSON_GOLDEN = (
    "UPDATE project_customer_project SET owner_user_id = %s, "
    "owner_group_id = NULL, updated_at = now() "
    "WHERE id = %s AND state = 'active' "
    "AND ((owner_user_id IS NULL AND owner_group_id IS NULL) "
    "OR owner_user_id = %s OR owner_group_id = %s)"
)
_ASSIGN_GROUP_GOLDEN = (
    "UPDATE project_customer_project SET owner_group_id = %s, "
    "owner_user_id = NULL, updated_at = now() "
    "WHERE id = %s AND state = 'active' "
    "AND ((owner_user_id IS NULL AND owner_group_id IS NULL) "
    "OR owner_user_id = %s OR owner_group_id = %s)"
)
_HISTORY_INSERT_GOLDEN = (
    "INSERT INTO project_assignment_history "
    "(customer_project_id, previous_owner_user_id, previous_owner_group_id, "
    "owner_user_id, owner_group_id, mode, actor_user_id, acted_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
)


def _owner_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "customer_external_id": "c-1",
        "name": "Project",
        "description": None,
        "state": "active",
        "source": "manual",
        "created_at": datetime(2026, 12, 1, tzinfo=UTC),
        "updated_at": datetime(2026, 12, 1, tzinfo=UTC),
        "owner_user_id": None,
        "owner_group_id": None,
        "execution_readiness": "pending",
    }
    row.update(overrides)
    return row


def test_project_reads_carry_owner_group_id(conn: FakeDSQL) -> None:
    conn.seed(
        "project_customer_project",
        [_owner_row(id="proj-g", owner_group_id="g-1")],
    )
    row = repository.get_project_by_id(conn, "proj-g")
    assert row is not None
    assert row["owner_user_id"] is None
    assert row["owner_group_id"] == "g-1"
    assert "owner_group_id" in repository._PROJECT_COLUMNS
    assert "owner_group_id" in repository._SELECT_PROJECT
    # One owner at a time: no seeded row carries both columns set.
    assert len(conn.tables["project_customer_project"]) == 1


def test_unassigned_queue_predicate_requires_both_owner_columns_null(
    conn: FakeDSQL,
) -> None:
    assert repository._UNASSIGNED_WHERE == (
        "owner_user_id IS NULL",
        "owner_group_id IS NULL",
    )
    conn.seed(
        "project_customer_project",
        [
            _owner_row(id="proj-none"),
            _owner_row(id="proj-person", owner_user_id="pm-1"),
            _owner_row(id="proj-group", owner_group_id="g-1"),
        ],
    )
    total, page = repository.list_unassigned_projects(conn, offset=0, limit=10)
    assert total == 1
    assert [row["id"] for row in page] == ["proj-none"]
    assert page[0]["owner_group_id"] is None
    assert page[0]["owner_user_id"] is None
    assert repository.count_unassigned_projects(conn) == 1
    assert [sql for sql, _ in conn.executed] == [
        repository._COUNT_UNASSIGNED,
        repository._SELECT_UNASSIGNED,
        repository._COUNT_UNASSIGNED,
    ]
    assert "owner_group_id IS NULL" in repository._SELECT_UNASSIGNED
    assert "owner_group_id IS NULL" in repository._COUNT_UNASSIGNED


def test_claim_update_clears_group_owner_and_binds_memberships(
    conn: FakeDSQL,
) -> None:
    assert repository._CLAIM_UPDATE == _CLAIM_UPDATE_GOLDEN
    conn.seed(
        "project_customer_project",
        [
            _owner_row(id="proj-none"),
            _owner_row(id="proj-group", owner_group_id="g-1"),
            _owner_row(id="proj-person", owner_user_id="pm-1"),
        ],
    )
    # An empty membership list matches only the unassigned row — never the
    # group-owned one (ISS-1 defence in the WHERE predicate).
    assert (
        repository.claim_project(
            conn, project_id="proj-group", caller_user_id="pm-2", member_group_ids=[]
        )
        is False
    )
    assert (
        repository.claim_project(
            conn,
            project_id="proj-person",
            caller_user_id="pm-2",
            member_group_ids=["g-1"],
        )
        is False
    )
    assert (
        repository.claim_project(
            conn, project_id="proj-none", caller_user_id="pm-2", member_group_ids=[]
        )
        is True
    )
    claimed = repository.get_project_by_id(conn, "proj-none")
    assert claimed is not None
    assert claimed["owner_user_id"] == "pm-2"
    assert claimed["owner_group_id"] is None

    # A member of the owning group claims the group-owned project, clearing
    # the group column.
    assert (
        repository.claim_project(
            conn,
            project_id="proj-group",
            caller_user_id="pm-2",
            member_group_ids=["g-1"],
        )
        is True
    )
    claimed_group = repository.get_project_by_id(conn, "proj-group")
    assert claimed_group is not None
    assert claimed_group["owner_user_id"] == "pm-2"
    assert claimed_group["owner_group_id"] is None
    assert conn.executed[0] == (_CLAIM_UPDATE_GOLDEN, ("pm-2", "proj-group", []))
    assert conn.executed[2] == (_CLAIM_UPDATE_GOLDEN, ("pm-2", "proj-none", []))
    assert conn.executed[4] == (_CLAIM_UPDATE_GOLDEN, ("pm-2", "proj-group", ["g-1"]))


def test_assign_updates_clear_the_other_owner_column(conn: FakeDSQL) -> None:
    assert repository._ASSIGN_PERSON_UPDATE == _ASSIGN_PERSON_GOLDEN
    assert repository._ASSIGN_GROUP_UPDATE == _ASSIGN_GROUP_GOLDEN
    conn.seed(
        "project_customer_project",
        [
            _owner_row(id="proj-group", owner_group_id="g-1"),
            _owner_row(id="proj-closed", state="closed"),
        ],
    )
    # Group-owned → person clears owner_group_id and carries the loaded pair.
    assert (
        repository.assign_project_to_person(
            conn,
            project_id="proj-group",
            target_owner="pm-2",
            previous_owner_user_id=None,
            previous_owner_group_id="g-1",
        )
        is True
    )
    row = repository.get_project_by_id(conn, "proj-group")
    assert row is not None
    assert row["owner_user_id"] == "pm-2"
    assert row["owner_group_id"] is None
    assert conn.executed[0] == (
        _ASSIGN_PERSON_GOLDEN,
        ("pm-2", "proj-group", None, "g-1"),
    )

    # Person-owned → group clears owner_user_id.
    assert (
        repository.assign_project_to_group(
            conn,
            project_id="proj-group",
            target_group_id="g-2",
            previous_owner_user_id="pm-2",
            previous_owner_group_id=None,
        )
        is True
    )
    row = repository.get_project_by_id(conn, "proj-group")
    assert row is not None
    assert row["owner_group_id"] == "g-2"
    assert row["owner_user_id"] is None
    assert conn.executed[2] == (
        _ASSIGN_GROUP_GOLDEN,
        ("g-2", "proj-group", "pm-2", None),
    )

    # A stale previous owner matches no row (the SQL NULL = NULL is never true).
    assert (
        repository.assign_project_to_group(
            conn,
            project_id="proj-group",
            target_group_id="g-3",
            previous_owner_user_id="pm-stale",
            previous_owner_group_id=None,
        )
        is False
    )
    # The state = 'active' guard refuses a closed project.
    assert (
        repository.assign_project_to_person(
            conn,
            project_id="proj-closed",
            target_owner="pm-2",
            previous_owner_user_id=None,
            previous_owner_group_id=None,
        )
        is False
    )


def test_insert_assignment_history_writes_both_owner_columns(
    conn: FakeDSQL,
) -> None:
    assert repository._ASSIGNMENT_HISTORY_INSERT == _HISTORY_INSERT_GOLDEN
    acted_at = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
    repository.insert_assignment_history(
        conn,
        project_id="proj-1",
        previous_owner_user_id="pm-1",
        previous_owner_group_id=None,
        owner_user_id=None,
        owner_group_id="g-1",
        mode="assign",
        actor_user_id="galaxy-admin",
        acted_at=acted_at,
    )
    assert conn.executed == [
        (
            _HISTORY_INSERT_GOLDEN,
            ("proj-1", "pm-1", None, None, "g-1", "assign", "galaxy-admin", acted_at),
        )
    ]
    assert conn.tables["project_assignment_history"][0] == {
        "customer_project_id": "proj-1",
        "previous_owner_user_id": "pm-1",
        "previous_owner_group_id": None,
        "owner_user_id": None,
        "owner_group_id": "g-1",
        "mode": "assign",
        "actor_user_id": "galaxy-admin",
        "acted_at": acted_at,
    }


def test_assignment_rule_sql_carries_both_target_columns(conn: FakeDSQL) -> None:
    assert repository._RULE_COLUMNS == (
        "id",
        "priority",
        "customer_external_id",
        "target_user_id",
        "target_group_id",
        "active",
        "created_at",
        "updated_at",
    )
    assert repository._INSERT_RULE == (
        "INSERT INTO project_assignment_rule "
        "(id, priority, customer_external_id, target_user_id, target_group_id, "
        "active) VALUES (%s, %s, %s, %s, %s, %s)"
    )
    assert repository._UPDATE_RULE == (
        "UPDATE project_assignment_rule SET priority = %s, customer_external_id = %s, "
        "target_user_id = %s, target_group_id = %s, active = %s, updated_at = now() "
        "WHERE id = %s"
    )
    assert repository._SELECT_ACTIVE_RULES == (
        "SELECT id, priority, customer_external_id, target_user_id, "
        "target_group_id, active, created_at, updated_at "
        "FROM project_assignment_rule WHERE active = %s ORDER BY priority ASC"
    )
    created = repository.insert_assignment_rule(
        conn,
        rule_id="r-1",
        priority=10,
        customer_external_id="c-1",
        target_user_id=None,
        target_group_id="g-1",
        active=True,
    )
    assert created["target_user_id"] is None
    assert created["target_group_id"] == "g-1"
    found = repository.get_assignment_rule_by_id(conn, "r-1")
    assert found is not None
    assert found["target_group_id"] == "g-1"

    updated = repository.update_assignment_rule(
        conn,
        rule_id="r-1",
        priority=20,
        customer_external_id="c-2",
        target_user_id="pm-1",
        target_group_id=None,
        active=True,
    )
    assert updated["target_user_id"] == "pm-1"
    assert updated["target_group_id"] is None

    assert [rule["id"] for rule in repository.list_active_assignment_rules(conn)] == [
        "r-1"
    ]
    total, rows = repository.list_assignment_rules(
        conn, offset=0, limit=10, active=True, customer_external_id="c-2"
    )
    assert total == 1
    assert rows[0]["target_user_id"] == "pm-1"
    total, rows = repository.list_assignment_rules(
        conn, offset=0, limit=10, active=False
    )
    assert total == 0

    repository.delete_assignment_rule(conn, rule_id="r-1")
    assert repository.get_assignment_rule_by_id(conn, "r-1") is None


def test_group_queue_lists_group_owned_projects_fifo(conn: FakeDSQL) -> None:
    assert repository._GROUP_QUEUE_ALL_WHERE == ("owner_group_id IS NOT NULL",)
    assert repository._GROUP_QUEUE_SCOPED_WHERE == ("owner_group_id = ANY(%s)",)
    assert repository._GROUP_QUEUE_ONE_WHERE == ("owner_group_id = %s",)
    conn.seed(
        "project_customer_project",
        [
            _owner_row(
                id="proj-b",
                owner_group_id="g-1",
                created_at=datetime(2026, 12, 2, tzinfo=UTC),
            ),
            _owner_row(
                id="proj-a",
                owner_group_id="g-1",
                created_at=datetime(2026, 12, 2, tzinfo=UTC),
            ),
            _owner_row(
                id="proj-c",
                owner_group_id="g-1",
                created_at=datetime(2026, 12, 1, tzinfo=UTC),
            ),
            _owner_row(
                id="proj-d",
                owner_group_id="g-2",
                created_at=datetime(2026, 12, 1, tzinfo=UTC),
            ),
            _owner_row(id="proj-none"),
            _owner_row(id="proj-person", owner_user_id="pm-1"),
        ],
    )
    conn.executed.clear()
    total, page = repository.list_group_queue(conn, group_id="g-1", offset=0, limit=10)
    assert total == 3
    assert [row["id"] for row in page] == ["proj-c", "proj-a", "proj-b"]
    assert conn.executed == [
        (
            ("SELECT COUNT(*) FROM project_customer_project WHERE owner_group_id = %s"),
            ("g-1",),
        ),
        (
            repository._SELECT_PROJECT + " WHERE owner_group_id = %s "
            "ORDER BY created_at ASC, id ASC LIMIT %s OFFSET %s",
            ("g-1", 10, 0),
        ),
    ]

    conn.executed.clear()
    total, page = repository.list_group_queue(
        conn, group_ids=["g-1"], offset=0, limit=10
    )
    assert total == 3
    assert [row["id"] for row in page] == ["proj-c", "proj-a", "proj-b"]
    assert conn.executed == [
        (
            (
                "SELECT COUNT(*) FROM project_customer_project "
                "WHERE owner_group_id = ANY(%s)"
            ),
            (["g-1"],),
        ),
        (
            repository._SELECT_PROJECT + " WHERE owner_group_id = ANY(%s) "
            "ORDER BY created_at ASC, id ASC LIMIT %s OFFSET %s",
            (["g-1"], 10, 0),
        ),
    ]

    # A caller in no group gets the empty list bind, which matches nothing.
    total, page = repository.list_group_queue(conn, group_ids=[], offset=0, limit=10)
    assert total == 0
    assert page == []

    # A platform admin with no group named sees every group-owned project.
    total, page = repository.list_group_queue(conn, admin=True, offset=0, limit=10)
    assert total == 4
    assert {row["id"] for row in page} == {"proj-a", "proj-b", "proj-c", "proj-d"}
    assert conn.executed[-2:] == [
        (
            (
                "SELECT COUNT(*) FROM project_customer_project "
                "WHERE owner_group_id IS NOT NULL"
            ),
            (),
        ),
        (
            repository._SELECT_PROJECT + " WHERE owner_group_id IS NOT NULL "
            "ORDER BY created_at ASC, id ASC LIMIT %s OFFSET %s",
            (10, 0),
        ),
    ]


def test_list_projects_owner_group_id_filter_narrows_count_and_page(
    conn: FakeDSQL,
) -> None:
    conn.seed(
        "project_customer_project",
        [
            _owner_row(id="proj-g1", customer_external_id="c-1", owner_group_id="g-1"),
            _owner_row(id="proj-g2", customer_external_id="c-2", owner_group_id="g-2"),
            _owner_row(id="proj-none", customer_external_id="c-1"),
        ],
    )
    conn.executed.clear()
    total, rows = repository.list_projects(
        conn, offset=0, limit=10, owner_group_id="g-1"
    )
    assert total == 1
    assert [row["id"] for row in rows] == ["proj-g1"]
    assert [sql for sql, _ in conn.executed] == [
        "SELECT COUNT(*) FROM project_customer_project WHERE owner_group_id = %s",
        repository._SELECT_PROJECT
        + " WHERE owner_group_id = %s ORDER BY created_at LIMIT %s OFFSET %s",
    ]
    assert conn.executed[0][1] == ("g-1",)
    assert conn.executed[1][1] == ("g-1", 10, 0)

    # Combined with the PM row-filter and the state filter.
    total, rows = repository.list_projects(
        conn,
        offset=0,
        limit=10,
        owner_group_id="g-1",
        row_filter=["c-1"],
        state="active",
    )
    assert total == 1
    assert [row["id"] for row in rows] == ["proj-g1"]


def test_eligible_target_sql_matches_the_design_constants_and_search_escape() -> None:
    assert repository._DISPLAY_NAME_SQL == directory.DISPLAY_NAME_SQL
    assert repository._ELIGIBLE_PERSON_WHERE == (
        "u.status = 'active' "
        "AND EXISTS (SELECT 1 FROM identity_user_role ur "
        "JOIN identity_role r ON r.id = ur.role_id "
        "WHERE ur.user_id = u.user_id AND r.name = 'customerProjectManager') "
        "AND (EXISTS (SELECT 1 FROM identity_customer_assignment ca "
        "WHERE ca.user_id = u.user_id AND ca.customer_key = %s) "
        "OR EXISTS (SELECT 1 FROM identity_user_group_member m "
        "JOIN identity_user_group_customer c ON c.group_id = m.group_id "
        "WHERE m.user_id = u.user_id AND c.customer_key = %s))"
    )
    assert repository._ELIGIBLE_PERSON_GROUP_PREDICATE == (
        " AND EXISTS (SELECT 1 FROM identity_user_group_member gm "
        "WHERE gm.user_id = u.user_id AND gm.group_id = %s)"
    )
    assert repository._ELIGIBLE_PERSON_SEARCH_PREDICATE == (
        " AND (" + repository._DISPLAY_NAME_SQL + " ILIKE %s ESCAPE '\\' "
        "OR EXISTS (SELECT 1 FROM identity_user_group_member sm "
        "JOIN identity_user_group g ON g.id = sm.group_id "
        "WHERE sm.user_id = u.user_id AND g.name ILIKE %s ESCAPE '\\'))"
    )
    assert (
        repository._ELIGIBLE_PERSON_SEARCH_PREDICATE.count("ILIKE %s ESCAPE '\\'") == 2
    )
    assert repository._ELIGIBLE_TASK_WHERE == (
        "u.status = 'active' AND u.user_id <> COALESCE(%s, '')"
    )
    assert repository._ELIGIBLE_GROUP_SEARCH_PREDICATE == (
        " WHERE g.name ILIKE %s ESCAPE '\\'"
    )

    count_sql, page_sql = repository.eligible_person_statements()
    assert count_sql == (
        "SELECT count(*) FROM identity_user u WHERE "
        + repository._ELIGIBLE_PERSON_WHERE
    )
    assert page_sql == (
        "SELECT u.user_id, "
        + repository._DISPLAY_NAME_SQL
        + " AS display_name FROM identity_user u WHERE "
        + repository._ELIGIBLE_PERSON_WHERE
        + " ORDER BY display_name ASC, u.user_id ASC LIMIT %s OFFSET %s"
    )
    group_count, group_page = repository.eligible_group_statements()
    assert group_count == "SELECT count(*) FROM identity_user_group g"
    assert group_page == (
        "SELECT g.id, g.name FROM identity_user_group g "
        "ORDER BY g.name_normalized ASC, g.id ASC LIMIT %s OFFSET %s"
    )


def test_eligible_person_statements_filter_and_escape_through_the_fake() -> None:
    conn = FakeDSQL()
    conn.seed_identity_user(
        "pm-active", email="ann@example.internal", display_name="Ann Cover"
    )
    conn.seed_identity_user(
        "pm-percent", email="p@example.internal", display_name="100% Coverage"
    )
    conn.seed_identity_user(
        "pm-other", email="x@example.internal", display_name="100X Coverage"
    )
    conn.seed_identity_user(
        "pm-group-only", email="go@example.internal", display_name="Group Only"
    )
    conn.seed_identity_user(
        "pm-inactive",
        email="i@example.internal",
        display_name="Idle PM",
        status="disabled",
    )
    conn.seed_identity_user(
        "user-no-role", email="n@example.internal", display_name="No Role"
    )
    conn.seed("identity_role", [{"id": "role-pm", "name": "customerProjectManager"}])
    conn.seed(
        "identity_user_role",
        [
            {"user_id": user_id, "role_id": "role-pm"}
            for user_id in (
                "pm-active",
                "pm-percent",
                "pm-other",
                "pm-group-only",
                "pm-inactive",
            )
        ],
    )
    conn.seed(
        "identity_customer_assignment",
        [
            {"user_id": user_id, "customer_key": "c-1"}
            for user_id in (
                "pm-active",
                "pm-percent",
                "pm-other",
                "pm-inactive",
                "user-no-role",
            )
        ],
    )
    conn.seed_user_group("g-1", "Connectivity PMs")
    conn.seed_user_group_member("g-1", "pm-group-only")
    conn.seed_user_group_customer("g-1", "c-1")

    count_sql, page_sql = repository.eligible_person_statements()
    assert conn.execute(count_sql, ("c-1", "c-1")).fetchall() == [(4,)]
    assert conn.execute(page_sql, ("c-1", "c-1", 10, 0)).fetchall() == [
        ("pm-percent", "100% Coverage"),
        ("pm-other", "100X Coverage"),
        ("pm-active", "Ann Cover"),
        ("pm-group-only", "Group Only"),
    ]

    # The search pattern is escaped once through directory.escape_like: a
    # literal '%' matches only the literal '%' row, never a wildcard.
    search_count, search_page = repository.eligible_person_statements(search=True)
    pattern = f"%{directory.escape_like('100%')}%"
    assert conn.execute(search_count, ("c-1", "c-1", pattern, pattern)).fetchall() == [
        (1,)
    ]
    assert conn.execute(
        search_page, ("c-1", "c-1", pattern, pattern, 10, 0)
    ).fetchall() == [("pm-percent", "100% Coverage")]

    # The search also matches a group name (the group membership EXISTS).
    group_pattern = f"%{directory.escape_like('Connectivity')}%"
    assert conn.execute(
        search_count, ("c-1", "c-1", group_pattern, group_pattern)
    ).fetchall() == [(1,)]
    assert conn.execute(
        search_page, ("c-1", "c-1", group_pattern, group_pattern, 10, 0)
    ).fetchall() == [("pm-group-only", "Group Only")]

    # The group-membership predicate is appended only for the owning group's
    # administrator.
    group_count, group_page = repository.eligible_person_statements(group_filter=True)
    assert conn.execute(group_count, ("c-1", "c-1", "g-1")).fetchall() == [(1,)]
    assert conn.execute(group_page, ("c-1", "c-1", "g-1", 10, 0)).fetchall() == [
        ("pm-group-only", "Group Only")
    ]

    # Task targets: active users other than the task's current owner (None
    # excludes nobody), searchable with the same escaped predicate.
    task_count, task_page = repository.eligible_person_statements(task=True)
    assert conn.execute(task_count, ("pm-active",)).fetchall() == [(4,)]
    assert conn.execute(task_count, (None,)).fetchall() == [(5,)]
    task_search_count, task_search_page = repository.eligible_person_statements(
        task=True, search=True
    )
    task_pattern = f"%{directory.escape_like('group')}%"
    assert conn.execute(
        task_search_count, ("pm-active", task_pattern, task_pattern)
    ).fetchall() == [(1,)]
    assert conn.execute(
        task_search_page, ("pm-active", task_pattern, task_pattern, 10, 0)
    ).fetchall() == [("pm-group-only", "Group Only")]
    assert conn.execute(task_page, ("pm-active", 10, 0)).fetchall() == [
        ("pm-percent", "100% Coverage"),
        ("pm-other", "100X Coverage"),
        ("pm-group-only", "Group Only"),
        ("user-no-role", "No Role"),
    ]


def test_eligible_group_statements_list_and_search_groups() -> None:
    conn = FakeDSQL()
    conn.seed_user_group("g-1", "Connectivity PMs")
    conn.seed_user_group("g-2", "Field Services")
    count_sql, page_sql = repository.eligible_group_statements()
    assert conn.execute(count_sql).fetchall() == [(2,)]
    assert conn.execute(page_sql, (10, 0)).fetchall() == [
        ("g-1", "Connectivity PMs"),
        ("g-2", "Field Services"),
    ]
    search_count, search_page = repository.eligible_group_statements(search=True)
    pattern = f"%{directory.escape_like('connect')}%"
    assert conn.execute(search_count, (pattern,)).fetchall() == [(1,)]
    assert conn.execute(search_page, (pattern, 10, 0)).fetchall() == [
        ("g-1", "Connectivity PMs")
    ]


def test_new_ownership_sql_binds_every_value(conn: FakeDSQL) -> None:
    """T4: every new ownership/eligible-target value travels as a bound
    parameter — the SQL text never carries user input."""
    evil = "g-1' OR '1'='1"
    conn.seed(
        "project_customer_project",
        [_owner_row(id="proj-1", owner_group_id=evil)],
    )
    repository.list_projects(conn, owner_group_id=evil)
    repository.list_group_queue(conn, group_id=evil)
    repository.list_group_queue(conn, group_ids=[evil])
    repository.claim_project(
        conn, project_id=evil, caller_user_id=evil, member_group_ids=[evil]
    )
    repository.assign_project_to_person(
        conn,
        project_id=evil,
        target_owner=evil,
        previous_owner_user_id=evil,
        previous_owner_group_id=evil,
    )
    repository.assign_project_to_group(
        conn,
        project_id=evil,
        target_group_id=evil,
        previous_owner_user_id=evil,
        previous_owner_group_id=evil,
    )
    repository.insert_assignment_history(
        conn,
        project_id=evil,
        previous_owner_user_id=evil,
        previous_owner_group_id=evil,
        owner_user_id=evil,
        owner_group_id=evil,
        mode="assign",
        actor_user_id=evil,
        acted_at=datetime.now(UTC),
    )
    repository.insert_assignment_rule(
        conn,
        rule_id=evil,
        priority=1,
        customer_external_id=evil,
        target_user_id=None,
        target_group_id=evil,
        active=True,
    )
    for sql, params in conn.executed:
        lowered = sql.lower()
        assert "or '1'='1" not in lowered
        assert "drop table" not in lowered
        if params:
            for value in params:
                if isinstance(value, str) and "or '1'='1" in value:
                    assert value not in sql
