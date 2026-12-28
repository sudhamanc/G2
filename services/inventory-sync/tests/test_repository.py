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
# Shared outbox publish tail (task 2.5, design §D row 4)
# --------------------------------------------------------------------------


def test_publish_rows_delegates_to_shared_outbox_binding(
    conn: FakeDSQL, provider: FakeDSQLProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``events.publish_rows`` is a shim over the shared ``OutboxBinding``
    tail: the binding carries the registry table + ``deps`` publisher factory,
    and marking runs through ``galaxy_common.outbox.mark_outbox_published``
    instead of a repository copy."""
    from galaxy_common import outbox
    from galaxy_common.testing import InMemoryPublisher

    from inventory_sync import deps, events

    assert isinstance(events.OUTBOX, outbox.OutboxBinding)
    assert events.OUTBOX.table == events.OUTBOX_TABLE
    assert events.OUTBOX.publisher is deps.get_publisher

    marked: list[tuple[str, str]] = []
    original = outbox.mark_outbox_published

    def spy(executor: Any, row_id: str, table: str) -> None:
        marked.append((row_id, table))
        original(executor, row_id, table)

    monkeypatch.setattr(outbox, "mark_outbox_published", spy)
    deps.set_publisher(InMemoryPublisher())
    conn.seed("inventory_sync_outbox", [{"id": "row-1", "published_at": None}])
    events.publish_rows(
        [events.OutboxRow(id="row-1", envelope={"id": "row-1"})], provider=provider
    )
    assert marked == [("row-1", "inventory_sync_outbox")]
    assert conn.tables["inventory_sync_outbox"][0]["published_at"] is not None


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
# SQL composition through the validated galaxy_common.db helpers (task 3.5)
# --------------------------------------------------------------------------


def test_list_helpers_compose_statements_through_validated_db_helpers(
    conn: FakeDSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The five paged list helpers compose their count and page statements
    through ``galaxy_common.db.count_from`` / ``select_from`` (design §E.1(b),
    ADR-0033) rather than hand-built SQL text."""
    calls: list[str] = []
    real_count = getattr(repo, "count_from", None)
    real_select = getattr(repo, "select_from", None)

    def spy_count(*args: Any, **kwargs: Any) -> str:
        calls.append("count_from")
        assert real_count is not None
        return str(real_count(*args, **kwargs))

    def spy_select(*args: Any, **kwargs: Any) -> str:
        calls.append("select_from")
        assert real_select is not None
        return str(real_select(*args, **kwargs))

    monkeypatch.setattr(repo, "count_from", spy_count, raising=False)
    monkeypatch.setattr(repo, "select_from", spy_select, raising=False)

    repo.list_updates(
        conn,
        state=None,
        order_id=None,
        order_item_id=None,
        inventory_type=None,
        offset=0,
        limit=10,
    )
    repo.list_projections(
        conn,
        order_id=None,
        order_item_id=None,
        site_id=None,
        inventory_type=None,
        offset=0,
        limit=10,
    )
    repo.list_fallout(
        conn,
        state=None,
        order_id=None,
        order_item_id=None,
        system_id=None,
        offset=0,
        limit=10,
    )
    repo.list_adoption_batches(conn, state=None, offset=0, limit=10)
    repo.list_adoption_entries(
        conn,
        batch_id=None,
        result=None,
        inventory_type=None,
        offset=0,
        limit=10,
    )
    assert calls == ["count_from", "select_from"] * 5


# --------------------------------------------------------------------------
# composed-statement goldens (task 3.5, design §E.3) — byte-identity proof
# --------------------------------------------------------------------------

# Captured from the pre-migration constants (exact SQL text, 2026-12-26).
_CAP_UPDATE_COLS = (
    "id, idempotency_key, inventory_type, action, order_id, order_item_id, "
    "site_id, inventory_item_id, payload, state, attempts, assigned_system_id, "
    "external_ref, last_error, confirmation_id, created_at, updated_at, "
    "sent_at, confirmed_at, cancelled_at, confirm_by"
)
_CAP_PROJECTION_COLS = (
    "id, order_id, order_item_id, site_id, inventory_type, state, "
    "last_confirmed_at, in_flight_update_id, created_at, updated_at"
)
_CAP_ASSIGNMENT_COLS = "inventory_type, system_id, updated_at, updated_by"
_CAP_FALLOUT_COLS = (
    "id, update_id, order_id, order_item_id, system_id, reason, state, "
    "created_at, resolved_at, adoption_entry_id, batch_id"
)
_CAP_BATCH_COLS = (
    "id, idempotency_key, state, entry_count, adopted_count, rejected_count, "
    "failed_count, dispatched_at, cancelled_at, created_at, updated_at"
)
_CAP_ENTRY_COLS = (
    "id, batch_id, entry_index, idempotency_key, inventory_type, customer_id, "
    "site_id, inventory_item_id, payload, state, attempts, assigned_system_id, "
    "external_ref, last_error, confirmation_id, created_at, updated_at, "
    "dispatched_at, confirmed_at, confirm_by"
)
_CAP_LIST_TAIL = " ORDER BY created_at DESC LIMIT %s OFFSET %s"


def test_golden_column_constants_render_captured_text() -> None:
    """The converted tuple column constants render the exact pre-migration
    ``_X_COLUMNS`` strings through ``galaxy_common.db.column_list``."""
    assert db.column_list(*repo._UPDATE_COLUMNS) == _CAP_UPDATE_COLS
    assert db.column_list(*repo._PROJECTION_COLUMNS) == _CAP_PROJECTION_COLS
    assert db.column_list(*repo._ASSIGNMENT_COLUMNS) == _CAP_ASSIGNMENT_COLS
    assert db.column_list(*repo._FALLOUT_COLUMNS) == _CAP_FALLOUT_COLS
    assert db.column_list(*repo._BATCH_COLUMNS) == _CAP_BATCH_COLS
    assert db.column_list(*repo._ENTRY_COLUMNS) == _CAP_ENTRY_COLS


def test_golden_select_constants_match_captured_text() -> None:
    """Every migrated SELECT constant equals the SQL text captured before the
    migration (design §E.3 byte-identity proof + regression pin)."""
    assert repo._SELECT_UPDATE_BY_ID == (
        f"SELECT {_CAP_UPDATE_COLS} FROM inventory_update WHERE id = %s"
    )
    assert repo._SELECT_UPDATE_BY_KEY == (
        f"SELECT {_CAP_UPDATE_COLS} FROM inventory_update WHERE idempotency_key = %s"
    )
    assert repo._SELECT_UPDATE_BY_EXTERNAL_REF == (
        f"SELECT {_CAP_UPDATE_COLS} FROM inventory_update WHERE external_ref = %s"
    )
    assert repo._SELECT_DUE == (
        f"SELECT {_CAP_UPDATE_COLS} FROM inventory_update "
        "WHERE state = ANY(%s) AND confirm_by < %s ORDER BY confirm_by LIMIT %s"
    )
    assert repo._SELECT_PROJECTION_BY_ID == (
        f"SELECT {_CAP_PROJECTION_COLS} FROM inventory_projection WHERE id = %s"
    )
    assert repo._SELECT_PROJECTION_BY_GRAIN == (
        f"SELECT {_CAP_PROJECTION_COLS} FROM inventory_projection "
        "WHERE order_id = %s AND order_item_id = %s AND site_id = %s "
        "AND inventory_type = %s"
    )
    assert repo._SELECT_ASSIGNMENT == (
        f"SELECT {_CAP_ASSIGNMENT_COLS} FROM inventory_assignment "
        "WHERE inventory_type = %s"
    )
    assert repo._SELECT_ALL_ASSIGNMENTS == (
        f"SELECT {_CAP_ASSIGNMENT_COLS} FROM inventory_assignment"
    )
    assert repo._SELECT_FALLOUT_BY_ID == (
        f"SELECT {_CAP_FALLOUT_COLS} FROM inventory_fallout WHERE id = %s"
    )
    assert repo._SELECT_BATCH_BY_ID == (
        f"SELECT {_CAP_BATCH_COLS} FROM adoption_batch WHERE id = %s"
    )
    assert repo._SELECT_BATCH_BY_KEY == (
        f"SELECT {_CAP_BATCH_COLS} FROM adoption_batch WHERE idempotency_key = %s"
    )
    assert repo._SELECT_ENTRY_BY_ID == (
        f"SELECT {_CAP_ENTRY_COLS} FROM adoption_entry WHERE id = %s"
    )
    assert repo._SELECT_ENTRY_BY_KEY == (
        f"SELECT {_CAP_ENTRY_COLS} FROM adoption_entry WHERE idempotency_key = %s"
    )
    assert repo._SELECT_ENTRY_BY_EXTERNAL_REF == (
        f"SELECT {_CAP_ENTRY_COLS} FROM adoption_entry "
        "WHERE external_ref = %s AND state = 'dispatched'"
    )
    assert repo._SELECT_IN_PROGRESS_BATCHES == (
        f"SELECT {_CAP_BATCH_COLS} FROM adoption_batch "
        "WHERE state = 'inProgress' ORDER BY created_at LIMIT %s"
    )
    assert repo._SELECT_ACCEPTED_BATCHES == (
        f"SELECT {_CAP_BATCH_COLS} FROM adoption_batch "
        "WHERE state = 'accepted' ORDER BY created_at LIMIT %s"
    )


def test_golden_list_helpers_execute_captured_sql(conn: FakeDSQL) -> None:
    """The five paged list helpers emit the exact pre-migration count and page
    SQL for the unfiltered collection."""
    repo.list_updates(
        conn,
        state=None,
        order_id=None,
        order_item_id=None,
        inventory_type=None,
        offset=0,
        limit=10,
    )
    assert conn.executed[-2][0] == "SELECT COUNT(*) FROM inventory_update"
    assert conn.executed[-1][0] == (
        f"SELECT {_CAP_UPDATE_COLS} FROM inventory_update{_CAP_LIST_TAIL}"
    )
    assert conn.executed[-1][1] == (10, 0)

    repo.list_projections(
        conn,
        order_id=None,
        order_item_id=None,
        site_id=None,
        inventory_type=None,
        offset=0,
        limit=10,
    )
    assert conn.executed[-2][0] == "SELECT COUNT(*) FROM inventory_projection"
    assert conn.executed[-1][0] == (
        f"SELECT {_CAP_PROJECTION_COLS} FROM inventory_projection{_CAP_LIST_TAIL}"
    )

    repo.list_fallout(
        conn,
        state=None,
        order_id=None,
        order_item_id=None,
        system_id=None,
        offset=0,
        limit=10,
    )
    assert conn.executed[-2][0] == "SELECT COUNT(*) FROM inventory_fallout"
    assert conn.executed[-1][0] == (
        f"SELECT {_CAP_FALLOUT_COLS} FROM inventory_fallout{_CAP_LIST_TAIL}"
    )

    repo.list_adoption_batches(conn, state=None, offset=0, limit=10)
    assert conn.executed[-2][0] == "SELECT COUNT(*) FROM adoption_batch"
    assert conn.executed[-1][0] == (
        f"SELECT {_CAP_BATCH_COLS} FROM adoption_batch{_CAP_LIST_TAIL}"
    )

    repo.list_adoption_entries(
        conn,
        batch_id=None,
        result=None,
        inventory_type=None,
        offset=0,
        limit=10,
    )
    assert conn.executed[-2][0] == "SELECT COUNT(*) FROM adoption_entry"
    assert conn.executed[-1][0] == (
        f"SELECT {_CAP_ENTRY_COLS} FROM adoption_entry{_CAP_LIST_TAIL}"
    )


def test_golden_filtered_list_sql_matches_captured_shape(conn: FakeDSQL) -> None:
    """The AND-joined filter fragments keep the exact fixed order and text."""
    repo.list_updates(
        conn,
        state="sent",
        order_id="order-1",
        order_item_id="oi-1",
        inventory_type="product",
        offset=5,
        limit=10,
    )
    assert conn.executed[0][0] == (
        "SELECT COUNT(*) FROM inventory_update WHERE state = %s AND "
        "order_id = %s AND order_item_id = %s AND inventory_type = %s"
    )
    assert conn.executed[1][0] == (
        f"SELECT {_CAP_UPDATE_COLS} FROM inventory_update "
        "WHERE state = %s AND order_id = %s AND order_item_id = %s "
        f"AND inventory_type = %s{_CAP_LIST_TAIL}"
    )
    assert conn.executed[1][1] == ("sent", "order-1", "oi-1", "product", 10, 5)


def test_golden_sweeper_and_batch_scans_execute_captured_sql(conn: FakeDSQL) -> None:
    """The LIMIT-only sweeps and the by-batch/count statements stay byte-identical."""
    repo.list_due(conn, now=NOW, batch=10)
    assert conn.executed[-1][0] == (
        f"SELECT {_CAP_UPDATE_COLS} FROM inventory_update "
        "WHERE state = ANY(%s) AND confirm_by < %s ORDER BY confirm_by LIMIT %s"
    )
    assert conn.executed[-1][1] == (["accepted", "sent"], NOW, 10)

    repo.list_in_progress_adoption_batches(conn, batch=7)
    assert conn.executed[-1][0] == (
        f"SELECT {_CAP_BATCH_COLS} FROM adoption_batch "
        "WHERE state = 'inProgress' ORDER BY created_at LIMIT %s"
    )
    assert conn.executed[-1][1] == (7,)

    repo.list_accepted_adoption_batches(conn, batch=7)
    assert conn.executed[-1][0] == (
        f"SELECT {_CAP_BATCH_COLS} FROM adoption_batch "
        "WHERE state = 'accepted' ORDER BY created_at LIMIT %s"
    )
    assert conn.executed[-1][1] == (7,)

    repo.list_adoption_entries_for_batch(conn, "batch-1")
    assert conn.executed[-1][0] == (
        f"SELECT {_CAP_ENTRY_COLS} FROM adoption_entry WHERE batch_id = %s"
    )
    assert conn.executed[-1][1] == ("batch-1",)

    repo.count_adoption_entries(conn, "batch-1", state="pending")
    assert conn.executed[-1][0] == (
        "SELECT COUNT(*) FROM adoption_entry WHERE batch_id = %s AND state = %s"
    )
    assert conn.executed[-1][1] == ("batch-1", "pending")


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
