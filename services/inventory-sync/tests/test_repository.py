"""Unit tests for ``repository.py`` (task 2.3) — every work function against
the in-memory fake executor, plus the T-7 injection proof: ``fields=``,
``state``-filter and ``{id}`` values are **bound parameters**, never
interpolated into SQL text.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from fakedb import FakeDSQL, FakeDSQLProvider
from galaxy_common import db

from inventory_sync import repository as repo

NOW = datetime(2026, 12, 6, 18, 0, 0, tzinfo=UTC)
LATER = NOW + timedelta(minutes=1)


@pytest.fixture
def conn() -> FakeDSQL:
    return FakeDSQL()


@pytest.fixture
def provider(conn: FakeDSQL) -> FakeDSQLProvider:
    return FakeDSQLProvider(conn)


def _insert_update(conn: FakeDSQL, **overrides: Any) -> str:
    values: dict[str, Any] = {
        "idempotency_key": "key-1",
        "inventory_type": "product",
        "action": "activate",
        "order_id": "order-1",
        "order_item_id": "oi-1",
        "site_id": "site-a",
        "inventory_item_id": None,
        "payload": {"inventoryType": "product"},
        "assigned_system_id": "inventory-simulator",
        "confirm_by": LATER,
    }
    values.update(overrides)
    return repo.insert_update(conn, **values)  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# insert / load
# --------------------------------------------------------------------------


def test_insert_update_stores_accepted_with_key(conn: FakeDSQL) -> None:
    update_id = _insert_update(conn)
    loaded = repo.load_update(conn, update_id)
    assert loaded is not None
    assert loaded["state"] == "accepted"
    assert loaded["attempts"] == 0
    assert loaded["idempotency_key"] == "key-1"
    assert loaded["payload"] == {"inventoryType": "product"}
    assert loaded["confirm_by"] is not None


def test_unique_idempotency_key_raises_non_retryably(conn: FakeDSQL) -> None:
    """The cross-entry guard (D3): a duplicate key raises UniqueViolation —
    the caller rolls back and returns the original instruction."""
    _insert_update(conn)
    with pytest.raises(psycopg.errors.UniqueViolation):
        _insert_update(conn, order_item_id="oi-2")


def test_unique_violation_is_not_an_occ_retry(conn: FakeDSQL) -> None:
    """UniqueViolation must NOT be classified retryable by db.is_retryable —
    the accept path relies on it propagating."""
    _insert_update(conn)
    try:
        _insert_update(conn)
    except psycopg.errors.UniqueViolation as exc:
        assert not db.is_retryable(exc)
    else:  # pragma: no cover
        pytest.fail("expected UniqueViolation")


def test_load_update_by_idempotency_key_and_external_ref(conn: FakeDSQL) -> None:
    update_id = _insert_update(conn)
    assert repo.load_update_by_idempotency_key(conn, "key-1")["id"] == update_id
    assert repo.load_update_by_idempotency_key(conn, "nope") is None
    assert repo.load_update_by_external_ref(conn, "inv-x") is None


def test_load_unknown_update_is_none(conn: FakeDSQL) -> None:
    assert repo.load_update(conn, "00000000-0000-4000-8000-000000000000") is None


# --------------------------------------------------------------------------
# collection queries (typed filters; values are parameters — T-7)
# --------------------------------------------------------------------------


def test_list_updates_filters_and_pages(conn: FakeDSQL) -> None:
    first = _insert_update(conn)
    second = _insert_update(conn, idempotency_key="key-2", order_item_id="oi-2")
    repo.mark_sent(
        conn, first, external_ref="inv-1", sent_at=NOW, confirm_by=LATER, attempts=1
    )
    total, rows = repo.list_updates(
        conn,
        state="sent",
        order_id=None,
        order_item_id=None,
        inventory_type=None,
        offset=0,
        limit=10,
    )
    assert total == 1
    assert [row["id"] for row in rows] == [first]
    total, rows = repo.list_updates(
        conn,
        state=None,
        order_id="order-1",
        order_item_id="oi-2",
        inventory_type="product",
        offset=0,
        limit=10,
    )
    assert total == 1
    assert [row["id"] for row in rows] == [second]


def test_list_updates_paging_headers_consistent(conn: FakeDSQL) -> None:
    for index in range(3):
        _insert_update(
            conn, idempotency_key=f"key-{index}", order_item_id=f"oi-{index}"
        )
    total, rows = repo.list_updates(
        conn,
        state=None,
        order_id=None,
        order_item_id=None,
        inventory_type=None,
        offset=1,
        limit=2,
    )
    assert total == 3
    assert len(rows) == 2


# --------------------------------------------------------------------------
# guarded transitions
# --------------------------------------------------------------------------


def test_mark_sent_guarded_on_accepted(conn: FakeDSQL) -> None:
    update_id = _insert_update(conn)
    assert repo.mark_sent(
        conn, update_id, external_ref="inv-1", sent_at=NOW, confirm_by=LATER, attempts=1
    )
    loaded = repo.load_update(conn, update_id)
    assert loaded is not None
    assert loaded["state"] == "sent"
    assert loaded["attempts"] == 1
    assert loaded["external_ref"] == "inv-1"
    # A second mark_sent is a lost race (no longer accepted).
    assert not repo.mark_sent(
        conn, update_id, external_ref="inv-1", sent_at=NOW, confirm_by=LATER, attempts=2
    )


def test_confirm_from_sent_guarded(conn: FakeDSQL) -> None:
    update_id = _insert_update(conn)
    repo.mark_sent(
        conn, update_id, external_ref="inv-1", sent_at=NOW, confirm_by=LATER, attempts=1
    )
    assert repo.confirm_from_sent(
        conn, update_id, confirmation_id="conf-1", confirmed_at=LATER
    )
    loaded = repo.load_update(conn, update_id)
    assert loaded is not None
    assert loaded["state"] == "confirmed"
    assert loaded["confirmation_id"] == "conf-1"
    assert loaded["confirm_by"] is None
    # Redelivery: the guard fails (already confirmed) — the caller no-ops.
    assert not repo.confirm_from_sent(
        conn, update_id, confirmation_id="conf-1", confirmed_at=LATER
    )


def test_confirm_from_accepted_guarded(conn: FakeDSQL) -> None:
    update_id = _insert_update(conn)
    assert repo.confirm_from_accepted(
        conn, update_id, confirmation_id="conf-1", confirmed_at=NOW
    )
    assert repo.load_update(conn, update_id)["state"] == "confirmed"
    # From sent it is a lost race (the sent path uses confirm_from_sent).
    other = _insert_update(conn, idempotency_key="key-2")
    repo.mark_sent(
        conn, other, external_ref="inv-2", sent_at=NOW, confirm_by=LATER, attempts=1
    )
    assert not repo.confirm_from_accepted(
        conn, other, confirmation_id="conf-2", confirmed_at=NOW
    )


def test_cancel_accepted_guarded_and_past_ponr(conn: FakeDSQL) -> None:
    accepted = _insert_update(conn)
    assert repo.cancel_accepted(conn, accepted, cancelled_at=NOW)
    assert repo.load_update(conn, accepted)["state"] == "cancelled"
    # Already cancelled: the guard fails (no-op path for the caller).
    assert not repo.cancel_accepted(conn, accepted, cancelled_at=NOW)
    # Dispatched: past the point of no return — the guard fails.
    sent = _insert_update(conn, idempotency_key="key-2")
    repo.mark_sent(
        conn, sent, external_ref="inv-2", sent_at=NOW, confirm_by=LATER, attempts=1
    )
    assert not repo.cancel_accepted(conn, sent, cancelled_at=NOW)


def test_mark_failed_guarded(conn: FakeDSQL) -> None:
    update_id = _insert_update(conn)
    assert repo.mark_failed(
        conn, update_id, last_error="rejected", expected_state="accepted"
    )
    loaded = repo.load_update(conn, update_id)
    assert loaded is not None
    assert loaded["state"] == "failed"
    assert loaded["last_error"] == "rejected"
    assert loaded["confirm_by"] is None
    # From confirmed it is a lost race.
    confirmed = _insert_update(conn, idempotency_key="key-2")
    repo.confirm_from_accepted(
        conn, confirmed, confirmation_id="conf-1", confirmed_at=NOW
    )
    assert not repo.mark_failed(
        conn, confirmed, last_error="x", expected_state="accepted"
    )


def test_retry_failed_to_sent_resets_attempts(conn: FakeDSQL) -> None:
    update_id = _insert_update(conn)
    repo.mark_sent(
        conn, update_id, external_ref="inv-1", sent_at=NOW, confirm_by=LATER, attempts=3
    )
    repo.mark_failed(conn, update_id, last_error="boom", expected_state="sent")
    assert repo.retry_failed_to_sent(conn, update_id, sent_at=NOW, confirm_by=LATER)
    loaded = repo.load_update(conn, update_id)
    assert loaded is not None
    assert loaded["state"] == "sent"
    assert loaded["attempts"] == 0
    assert loaded["last_error"] is None
    # Non-failed: the guard fails (409 StateConflict path).
    assert not repo.retry_failed_to_sent(conn, update_id, sent_at=NOW, confirm_by=LATER)


def test_record_retryable_failure_keeps_state(conn: FakeDSQL) -> None:
    update_id = _insert_update(conn)
    assert repo.record_retryable_failure(
        conn,
        update_id,
        attempts=1,
        confirm_by=LATER,
        last_error="timeout",
        expected_state="accepted",
    )
    loaded = repo.load_update(conn, update_id)
    assert loaded is not None
    assert loaded["state"] == "accepted"  # stays cancellable
    assert loaded["attempts"] == 1
    assert loaded["last_error"] == "timeout"


def test_extend_deadline_guarded(conn: FakeDSQL) -> None:
    update_id = _insert_update(conn)
    repo.mark_sent(
        conn, update_id, external_ref="inv-1", sent_at=NOW, confirm_by=NOW, attempts=1
    )
    assert repo.extend_deadline(
        conn, update_id, attempts=2, confirm_by=LATER, expected_state="sent"
    )
    loaded = repo.load_update(conn, update_id)
    assert loaded is not None
    assert loaded["attempts"] == 2
    assert loaded["external_ref"] == "inv-1"


# --------------------------------------------------------------------------
# sweeper scan
# --------------------------------------------------------------------------


def test_list_due_returns_past_deadline_instructions(conn: FakeDSQL) -> None:
    past = NOW - timedelta(minutes=1)
    future = NOW + timedelta(minutes=5)
    _insert_update(conn, confirm_by=past)  # accepted, due
    _insert_update(conn, idempotency_key="key-2", confirm_by=future)  # not due
    due = repo.list_due(conn, now=NOW, batch=10)
    assert len(due) == 1
    assert due[0]["idempotency_key"] == "key-1"


def test_list_due_respects_batch(conn: FakeDSQL) -> None:
    past = NOW - timedelta(minutes=1)
    for index in range(5):
        _insert_update(conn, idempotency_key=f"key-{index}", confirm_by=past)
    assert len(repo.list_due(conn, now=NOW, batch=2)) == 2


# --------------------------------------------------------------------------
# projection
# --------------------------------------------------------------------------


def test_upsert_projection_pending_creates_then_touches(conn: FakeDSQL) -> None:
    entry_id = repo.upsert_projection_pending(
        conn,
        order_id="order-1",
        order_item_id="oi-1",
        site_id="site-a",
        inventory_type="product",
        in_flight_update_id="upd-1",
    )
    entry = repo.load_projection(conn, entry_id)
    assert entry is not None
    assert entry["state"] == "pending"
    assert entry["in_flight_update_id"] == "upd-1"
    # Same grain again: no second entry, the in-flight ref moves.
    again = repo.upsert_projection_pending(
        conn,
        order_id="order-1",
        order_item_id="oi-1",
        site_id="site-a",
        inventory_type="product",
        in_flight_update_id="upd-2",
    )
    assert again == entry_id
    assert repo.load_projection(conn, entry_id)["in_flight_update_id"] == "upd-2"


def test_grain_unique_per_site_sentinel(conn: FakeDSQL) -> None:
    """The '' site sentinel keeps the grain total: two siteless entries for
    the same (order, order item, type) collide — one entry."""
    first = repo.upsert_projection_pending(
        conn,
        order_id="order-1",
        order_item_id="oi-1",
        site_id="",
        inventory_type="product",
        in_flight_update_id="upd-1",
    )
    second = repo.upsert_projection_pending(
        conn,
        order_id="order-1",
        order_item_id="oi-1",
        site_id="",
        inventory_type="product",
        in_flight_update_id="upd-2",
    )
    assert first == second


def test_confirm_projection_updates_state_and_clears_in_flight(conn: FakeDSQL) -> None:
    entry_id = repo.upsert_projection_pending(
        conn,
        order_id="order-1",
        order_item_id="oi-1",
        site_id="site-a",
        inventory_type="product",
        in_flight_update_id="upd-1",
    )
    repo.confirm_projection(
        conn,
        order_id="order-1",
        order_item_id="oi-1",
        site_id="site-a",
        inventory_type="product",
        state="active",
        last_confirmed_at=NOW,
    )
    entry = repo.load_projection(conn, entry_id)
    assert entry is not None
    assert entry["state"] == "active"
    assert entry["last_confirmed_at"] == NOW.isoformat()
    assert entry["in_flight_update_id"] is None


def test_clear_projection_in_flight_leaves_confirmed_state(conn: FakeDSQL) -> None:
    entry_id = repo.upsert_projection_pending(
        conn,
        order_id="order-1",
        order_item_id="oi-1",
        site_id="site-a",
        inventory_type="product",
        in_flight_update_id="upd-1",
    )
    repo.confirm_projection(
        conn,
        order_id="order-1",
        order_item_id="oi-1",
        site_id="site-a",
        inventory_type="product",
        state="active",
        last_confirmed_at=NOW,
    )
    # A later failed update's in-flight clear must not touch the confirmed
    # entry (its in_flight_update_id is already NULL).
    repo.clear_projection_in_flight(conn, "upd-1")
    entry = repo.load_projection(conn, entry_id)
    assert entry is not None
    assert entry["state"] == "active"
    assert entry["in_flight_update_id"] is None


def test_list_projections_filters(conn: FakeDSQL) -> None:
    repo.upsert_projection_pending(
        conn,
        order_id="order-1",
        order_item_id="oi-1",
        site_id="site-a",
        inventory_type="product",
        in_flight_update_id="upd-1",
    )
    repo.upsert_projection_pending(
        conn,
        order_id="order-1",
        order_item_id="oi-2",
        site_id="site-b",
        inventory_type="service",
        in_flight_update_id="upd-2",
    )
    total, rows = repo.list_projections(
        conn,
        order_id="order-1",
        order_item_id=None,
        site_id="site-a",
        inventory_type=None,
        offset=0,
        limit=10,
    )
    assert total == 1
    assert rows[0]["order_item_id"] == "oi-1"


# --------------------------------------------------------------------------
# assignment
# --------------------------------------------------------------------------


def test_assignment_read_replace_and_unassigned_marker(conn: FakeDSQL) -> None:
    conn.seed(
        "inventory_assignment",
        [
            {
                "inventory_type": "product",
                "system_id": "inventory-simulator",
                "updated_at": NOW,
                "updated_by": "galaxy-admin",
            },
            {
                "inventory_type": "service",
                "system_id": "inventory-simulator",
                "updated_at": NOW,
                "updated_by": "galaxy-admin",
            },
            {
                "inventory_type": "resource",
                "system_id": None,
                "updated_at": NOW,
                "updated_by": None,
            },
        ],
    )
    assignments = repo.list_assignments(conn)
    assert len(assignments) == 3
    product = repo.load_assignment(conn, "product")
    assert product is not None and product["system_id"] == "inventory-simulator"
    resource = repo.load_assignment(conn, "resource")
    assert resource is not None and resource["system_id"] is None
    assert repo.load_assignment(conn, "unknown") is None

    repo.replace_assignment(
        conn,
        inventory_type="product",
        system_id="inventory-simulator-2",
        updated_by="ops-sub",
    )
    product = repo.load_assignment(conn, "product")
    assert product is not None
    assert product["system_id"] == "inventory-simulator-2"
    assert product["updated_by"] == "ops-sub"


# --------------------------------------------------------------------------
# fallout
# --------------------------------------------------------------------------


def test_fallout_insert_resolve_and_filters(conn: FakeDSQL) -> None:
    fallout_id = repo.insert_fallout(
        conn,
        update_id="upd-1",
        order_id="order-1",
        order_item_id="oi-1",
        system_id="inventory-simulator",
        reason="rejected",
    )
    item = repo.load_fallout(conn, fallout_id)
    assert item is not None
    assert item["state"] == "open"
    assert repo.resolve_open_fallout(conn, "upd-1")
    item = repo.load_fallout(conn, fallout_id)
    assert item is not None
    assert item["state"] == "resolved"
    assert item["resolved_at"] is not None
    # Resolving twice is a no-op (the guard fails).
    assert not repo.resolve_open_fallout(conn, "upd-1")

    repo.insert_fallout(
        conn,
        update_id="upd-2",
        order_id="order-2",
        order_item_id="oi-9",
        system_id="other-system",
        reason="timeout",
    )
    total, rows = repo.list_fallout(
        conn,
        state="open",
        order_id=None,
        order_item_id=None,
        system_id="other-system",
        offset=0,
        limit=10,
    )
    assert total == 1
    assert rows[0]["update_id"] == "upd-2"


# --------------------------------------------------------------------------
# outbox marking
# --------------------------------------------------------------------------


def test_mark_outbox_published_is_conditional(conn: FakeDSQL) -> None:
    conn.seed(
        "inventory_sync_outbox",
        [
            {"id": "row-1", "published_at": None},
            {"id": "row-2", "published_at": NOW},
        ],
    )
    repo.mark_outbox_published(conn, "row-1")
    repo.mark_outbox_published(conn, "row-2")  # no-op: already published
    rows = conn.tables["inventory_sync_outbox"]
    assert rows[0]["published_at"] is not None
    assert rows[1]["published_at"] == NOW


# --------------------------------------------------------------------------
# T-7: injection proof — values are bound parameters, never SQL text
# --------------------------------------------------------------------------


def test_filter_and_id_values_are_bound_parameters(conn: FakeDSQL) -> None:
    """A hostile filter value must never reach the SQL text: every statement
    the repository issues for a filtered list carries the value only in the
    parameter tuple."""
    hostile = "'; DROP TABLE inventory_update; --"
    repo.list_updates(
        conn,
        state=hostile,
        order_id=hostile,
        order_item_id=hostile,
        inventory_type=hostile,
        offset=0,
        limit=10,
    )
    repo.load_update(conn, hostile)
    repo.list_projections(
        conn,
        order_id=hostile,
        order_item_id=hostile,
        site_id=hostile,
        inventory_type=hostile,
        offset=0,
        limit=10,
    )
    repo.list_fallout(
        conn,
        state=hostile,
        order_id=hostile,
        order_item_id=hostile,
        system_id=hostile,
        offset=0,
        limit=10,
    )
    for sql, _ in conn.executed:
        assert hostile not in sql, f"value interpolated into SQL: {sql!r}"
        # The value rides in the params tuple, never in the SQL text.
        assert "DROP TABLE" not in sql


def test_fields_selection_never_reaches_sql(conn: FakeDSQL) -> None:
    """``fields=`` is a post-query projection in the handlers — the repository
    issues no statement mentioning it."""
    repo.list_updates(
        conn,
        state=None,
        order_id=None,
        order_item_id=None,
        inventory_type=None,
        offset=0,
        limit=10,
    )
    for sql, _ in conn.executed:
        assert "fields" not in sql.lower()


# --------------------------------------------------------------------------
# transaction integration (the provider path)
# --------------------------------------------------------------------------


def test_transaction_runs_work_functions(provider: FakeDSQLProvider) -> None:
    def work(conn: Any) -> str:
        return repo.insert_update(
            conn,
            idempotency_key="key-tx",
            inventory_type="service",
            action="terminate",
            order_id="order-1",
            order_item_id="oi-1",
            site_id=None,
            inventory_item_id=None,
            payload={},
            assigned_system_id="inventory-simulator",
            confirm_by=LATER,
        )

    update_id = db.transaction(work, provider=provider)
    loaded = db.transaction(
        lambda conn: repo.load_update(conn, update_id), provider=provider
    )
    assert loaded is not None
    assert loaded["state"] == "accepted"
