"""Repository tests (task 2.3) — every work function against the in-memory
fake executor, plus the parameter-binding assertion (threat-model 7): filter
and ``{id}`` values are bound parameters and never interpolated into the SQL
text.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from fakedb import FakeDSQL
from galaxy_common.db import column_list

from billing_bridge import repository

NOW = datetime(2026, 12, 1, 9, 0, 0, tzinfo=UTC)


def _insert(conn: FakeDSQL, *, key: str = "key-1", kind: str = "charge-start") -> str:
    return repository.insert_instruction(
        conn,
        idempotency_key=key,
        kind=kind,
        order_id="po-77",
        order_item_id="oi-9",
        product_specification_id="spec-1",
        billing_account_id="ba-77",
        charge_start_date=datetime(2026, 12, 1).date(),
        system_id="nrm-simulator",
        external_charge_ref=None,
        confirm_by=NOW + timedelta(seconds=30),
    )


# --------------------------------------------------------------------------
# instruction — reads
# --------------------------------------------------------------------------


def test_insert_and_load_roundtrip(db_conn: FakeDSQL) -> None:
    instruction_id = _insert(db_conn)
    loaded = repository.load_instruction(db_conn, instruction_id)
    assert loaded is not None
    assert loaded["id"] == instruction_id
    assert loaded["state"] == "accepted"
    assert loaded["kind"] == "charge-start"
    assert loaded["order_id"] == "po-77"
    assert loaded["order_item_id"] == "oi-9"
    assert loaded["billing_account_id"] == "ba-77"
    assert loaded["attempts"] == 0
    assert loaded["system_id"] == "nrm-simulator"
    assert loaded["external_charge_ref"] is None


def test_load_by_idempotency_key_and_external_ref(db_conn: FakeDSQL) -> None:
    instruction_id = _insert(db_conn)
    by_key = repository.load_instruction_by_idempotency_key(db_conn, "key-1")
    assert by_key is not None and by_key["id"] == instruction_id
    assert repository.list_instructions_by_external_ref(db_conn, "ch-x") == []
    repository.mark_sent(
        db_conn,
        instruction_id,
        external_ref="ch-x",
        system_id="nrm-simulator",
        sent_at=NOW,
        confirm_by=NOW + timedelta(minutes=2),
        attempts=1,
    )
    by_ref = repository.list_instructions_by_external_ref(db_conn, "ch-x")
    assert len(by_ref) == 1 and by_ref[0]["id"] == instruction_id


def test_list_by_external_ref_returns_every_match_oldest_first(
    db_conn: FakeDSQL,
) -> None:
    """CR-BB-02: a charge-start and its charge-stop share the charge ref —
    the lookup returns BOTH rows, oldest first, so the caller (not the row
    order) decides which instruction a confirmation correlates to."""
    start_id = _insert(db_conn, key="key-start")
    repository.mark_sent(
        db_conn,
        start_id,
        external_ref="ch-x",
        system_id="nrm-simulator",
        sent_at=NOW,
        confirm_by=NOW + timedelta(minutes=2),
        attempts=1,
    )
    stop_id = _insert(db_conn, key="key-stop", kind="charge-stop")
    repository.mark_sent(
        db_conn,
        stop_id,
        external_ref="ch-x",
        system_id="nrm-simulator",
        sent_at=NOW + timedelta(minutes=1),
        confirm_by=NOW + timedelta(minutes=3),
        attempts=1,
    )
    # Deterministic timestamps (FakeDSQL stamps now() per insert).
    rows = db_conn.tables["billing_instruction"]
    rows[0]["created_at"] = NOW.isoformat()
    rows[1]["created_at"] = (NOW + timedelta(minutes=1)).isoformat()
    matched = repository.list_instructions_by_external_ref(db_conn, "ch-x")
    assert [row["id"] for row in matched] == [start_id, stop_id]
    assert [row["kind"] for row in matched] == ["charge-start", "charge-stop"]


def test_duplicate_idempotency_key_raises_unique_violation(
    db_conn: FakeDSQL,
) -> None:
    """The cross-entry guard (D3): the second insert with the same key raises
    ``psycopg.errors.UniqueViolation`` — non-retryable by design."""
    _insert(db_conn)
    with pytest.raises(psycopg.errors.UniqueViolation):
        _insert(db_conn)


def test_list_instructions_filters_and_totals(db_conn: FakeDSQL) -> None:
    first = _insert(db_conn, key="key-1")
    second = _insert(db_conn, key="key-2", kind="charge-stop")
    repository.mark_failed(
        db_conn, second, last_error="rejected", expected_state="accepted"
    )
    total, page = repository.list_instructions(
        db_conn,
        state="failed",
        kind="charge-stop",
        order_id=None,
        order_item_id=None,
        billing_account_id=None,
        offset=0,
        limit=10,
    )
    assert total == 1
    assert [row["id"] for row in page] == [second]
    total_all, page_all = repository.list_instructions(
        db_conn,
        state=None,
        kind=None,
        order_id="po-77",
        order_item_id=None,
        billing_account_id="ba-77",
        offset=0,
        limit=10,
    )
    assert total_all == 2
    assert {row["id"] for row in page_all} == {first, second}


def test_list_due_returns_past_deadline_instructions(db_conn: FakeDSQL) -> None:
    accepted_id = _insert(db_conn, key="key-1")
    sent_id = _insert(db_conn, key="key-2")
    repository.mark_sent(
        db_conn,
        sent_id,
        external_ref="ch-x",
        system_id="nrm-simulator",
        sent_at=NOW,
        confirm_by=NOW - timedelta(seconds=1),
        attempts=1,
    )
    due = repository.list_due(db_conn, now=NOW, batch=50)
    due_ids = {row["id"] for row in due}
    assert sent_id in due_ids
    assert accepted_id not in due_ids  # confirm_by is in the future


# --------------------------------------------------------------------------
# instruction — guarded transitions
# --------------------------------------------------------------------------


def test_mark_sent_is_guarded(db_conn: FakeDSQL) -> None:
    instruction_id = _insert(db_conn)
    applied = repository.mark_sent(
        db_conn,
        instruction_id,
        external_ref="ch-x",
        system_id="nrm-simulator",
        sent_at=NOW,
        confirm_by=NOW + timedelta(minutes=2),
        attempts=1,
    )
    assert applied is True
    loaded = repository.load_instruction(db_conn, instruction_id)
    assert loaded is not None
    assert loaded["state"] == "sent"
    assert loaded["system_id"] == "nrm-simulator"
    assert loaded["external_charge_ref"] == "ch-x"
    # A second mark_sent loses the race (the state is no longer accepted).
    assert (
        repository.mark_sent(
            db_conn,
            instruction_id,
            external_ref="ch-x",
            system_id="nrm-simulator",
            sent_at=NOW,
            confirm_by=NOW,
            attempts=2,
        )
        is False
    )


def test_confirm_from_sent_is_guarded_and_stamps_ref(db_conn: FakeDSQL) -> None:
    instruction_id = _insert(db_conn)
    repository.mark_sent(
        db_conn,
        instruction_id,
        external_ref="ch-x",
        system_id="nrm-simulator",
        sent_at=NOW,
        confirm_by=NOW + timedelta(minutes=2),
        attempts=1,
    )
    applied = repository.confirm_from_sent(
        db_conn,
        instruction_id,
        confirmation_id="conf-1",
        confirmed_at=NOW + timedelta(seconds=5),
        external_ref="ch-x",
    )
    assert applied is True
    loaded = repository.load_instruction(db_conn, instruction_id)
    assert loaded is not None
    assert loaded["state"] == "confirmed"
    assert loaded["confirmation_id"] == "conf-1"
    assert loaded["confirm_by"] is None
    # Redelivery: the guard lost the race (already confirmed).
    assert (
        repository.confirm_from_sent(
            db_conn,
            instruction_id,
            confirmation_id="conf-1",
            confirmed_at=NOW,
            external_ref="ch-x",
        )
        is False
    )


def test_cancel_accepted_is_guarded(db_conn: FakeDSQL) -> None:
    instruction_id = _insert(db_conn)
    assert repository.cancel_accepted(db_conn, instruction_id, cancelled_at=NOW) is True
    loaded = repository.load_instruction(db_conn, instruction_id)
    assert loaded is not None and loaded["state"] == "cancelled"
    assert (
        repository.cancel_accepted(db_conn, instruction_id, cancelled_at=NOW) is False
    )


def test_retry_failed_to_sent_is_guarded_and_keeps_attempts(
    db_conn: FakeDSQL,
) -> None:
    instruction_id = _insert(db_conn)
    repository.mark_failed(
        db_conn, instruction_id, last_error="rejected", expected_state="accepted"
    )
    applied = repository.retry_failed_to_sent(
        db_conn, instruction_id, sent_at=NOW, confirm_by=NOW + timedelta(minutes=2)
    )
    assert applied is True
    loaded = repository.load_instruction(db_conn, instruction_id)
    assert loaded is not None
    assert loaded["state"] == "sent"
    assert loaded["last_error"] is None
    # Not failed → the guard refuses (409 StateConflict at the caller).
    assert (
        repository.retry_failed_to_sent(
            db_conn, instruction_id, sent_at=NOW, confirm_by=NOW
        )
        is False
    )


def test_record_retryable_failure_keeps_state(db_conn: FakeDSQL) -> None:
    instruction_id = _insert(db_conn)
    applied = repository.record_retryable_failure(
        db_conn,
        instruction_id,
        attempts=1,
        confirm_by=NOW + timedelta(seconds=2),
        last_error="target-timeout",
        expected_state="accepted",
    )
    assert applied is True
    loaded = repository.load_instruction(db_conn, instruction_id)
    assert loaded is not None
    assert loaded["state"] == "accepted"  # stays — retries are not transitions
    assert loaded["attempts"] == 1
    assert loaded["last_error"] == "target-timeout"


def test_extend_deadline_is_guarded(db_conn: FakeDSQL) -> None:
    instruction_id = _insert(db_conn)
    repository.mark_sent(
        db_conn,
        instruction_id,
        external_ref="ch-x",
        system_id="nrm-simulator",
        sent_at=NOW,
        confirm_by=NOW + timedelta(minutes=2),
        attempts=1,
    )
    assert (
        repository.extend_deadline(
            db_conn,
            instruction_id,
            attempts=2,
            confirm_by=NOW + timedelta(minutes=4),
            expected_state="sent",
        )
        is True
    )
    loaded = repository.load_instruction(db_conn, instruction_id)
    assert loaded is not None and loaded["attempts"] == 2


# --------------------------------------------------------------------------
# billing_state
# --------------------------------------------------------------------------


def test_upsert_state_pending_creates_then_touches(db_conn: FakeDSQL) -> None:
    first = repository.upsert_state_pending(
        db_conn,
        order_id="po-77",
        order_item_id="oi-9",
        billing_account_id="ba-77",
        in_flight_instruction_id="instr-1",
        in_flight_instruction_kind="charge-start",
        transitioned_at=NOW,
    )
    entry = repository.load_state(db_conn, first)
    assert entry is not None
    assert entry["state"] == "pending"
    assert entry["in_flight_instruction_id"] == "instr-1"
    second = repository.upsert_state_pending(
        db_conn,
        order_id="po-77",
        order_item_id="oi-9",
        billing_account_id="ba-77",
        in_flight_instruction_id="instr-2",
        in_flight_instruction_kind="charge-stop",
        transitioned_at=NOW,
    )
    assert second == first  # same grain — one entry
    entry = repository.load_state(db_conn, first)
    assert entry is not None
    assert entry["in_flight_instruction_id"] == "instr-2"
    assert entry["state"] == "pending"  # unchanged


def test_upsert_not_billable(db_conn: FakeDSQL) -> None:
    entry_id = repository.upsert_not_billable(
        db_conn,
        order_id="po-77",
        order_item_id="oi-11",
        billing_account_id="ba-77",
        transitioned_at=NOW,
    )
    entry = repository.load_state(db_conn, entry_id)
    assert entry is not None
    assert entry["state"] == "not-billable"
    assert entry["in_flight_instruction_id"] is None
    # Existing entry → updated in place.
    again = repository.upsert_not_billable(
        db_conn,
        order_id="po-77",
        order_item_id="oi-11",
        billing_account_id="ba-77",
        transitioned_at=NOW + timedelta(seconds=1),
    )
    assert again == entry_id


def test_confirm_state_sets_active_and_clears_in_flight(db_conn: FakeDSQL) -> None:
    entry_id = repository.upsert_state_pending(
        db_conn,
        order_id="po-77",
        order_item_id="oi-9",
        billing_account_id="ba-77",
        in_flight_instruction_id="instr-1",
        in_flight_instruction_kind="charge-start",
        transitioned_at=NOW,
    )
    repository.confirm_state(
        db_conn,
        order_id="po-77",
        order_item_id="oi-9",
        state="active",
        transitioned_at=NOW + timedelta(seconds=5),
        external_charge_ref="ch-x",
    )
    entry = repository.load_state(db_conn, entry_id)
    assert entry is not None
    assert entry["state"] == "active"
    assert entry["external_charge_ref"] == "ch-x"
    assert entry["in_flight_instruction_id"] is None


def test_fail_state_charge_stop_keeps_active(db_conn: FakeDSQL) -> None:
    entry_id = repository.upsert_state_pending(
        db_conn,
        order_id="po-77",
        order_item_id="oi-9",
        billing_account_id="ba-77",
        in_flight_instruction_id="instr-1",
        in_flight_instruction_kind="charge-start",
        transitioned_at=NOW,
    )
    repository.confirm_state(
        db_conn,
        order_id="po-77",
        order_item_id="oi-9",
        state="active",
        transitioned_at=NOW,
        external_charge_ref="ch-x",
    )
    # A charge-stop failure keeps the charge active (design §3.5).
    repository.fail_state(
        db_conn,
        order_id="po-77",
        order_item_id="oi-9",
        state="active",
        transitioned_at=NOW + timedelta(seconds=1),
    )
    entry = repository.load_state(db_conn, entry_id)
    assert entry is not None
    assert entry["state"] == "active"
    assert entry["in_flight_instruction_id"] is None
    # A charge-start failure → failed.
    repository.fail_state(
        db_conn,
        order_id="po-77",
        order_item_id="oi-9",
        state="failed",
        transitioned_at=NOW + timedelta(seconds=2),
    )
    entry = repository.load_state(db_conn, entry_id)
    assert entry is not None and entry["state"] == "failed"


def test_clear_state_in_flight_leaves_state_unchanged(db_conn: FakeDSQL) -> None:
    entry_id = repository.upsert_state_pending(
        db_conn,
        order_id="po-77",
        order_item_id="oi-9",
        billing_account_id="ba-77",
        in_flight_instruction_id="instr-1",
        in_flight_instruction_kind="charge-start",
        transitioned_at=NOW,
    )
    repository.clear_state_in_flight(db_conn, "instr-1")
    entry = repository.load_state(db_conn, entry_id)
    assert entry is not None
    assert entry["state"] == "pending"  # unchanged (cancel-before-dispatch)
    assert entry["in_flight_instruction_id"] is None


def test_list_states_filters_and_totals(db_conn: FakeDSQL) -> None:
    repository.upsert_state_pending(
        db_conn,
        order_id="po-77",
        order_item_id="oi-9",
        billing_account_id="ba-77",
        in_flight_instruction_id="instr-1",
        in_flight_instruction_kind="charge-start",
        transitioned_at=NOW,
    )
    repository.upsert_not_billable(
        db_conn,
        order_id="po-77",
        order_item_id="oi-11",
        billing_account_id="ba-88",
        transitioned_at=NOW,
    )
    total, page = repository.list_states(
        db_conn,
        order_id=None,
        order_item_id=None,
        billing_account_id="ba-88",
        state="not-billable",
        offset=0,
        limit=10,
    )
    assert total == 1
    assert page[0]["order_item_id"] == "oi-11"
    total_all, _ = repository.list_states(
        db_conn,
        order_id="po-77",
        order_item_id=None,
        billing_account_id=None,
        state=None,
        offset=0,
        limit=10,
    )
    assert total_all == 2


# --------------------------------------------------------------------------
# billing_fallout
# --------------------------------------------------------------------------


def test_fallout_insert_resolve_load_list(db_conn: FakeDSQL) -> None:
    fallout_id = repository.insert_fallout(
        db_conn,
        instruction_id="instr-1",
        order_id="po-77",
        order_item_id="oi-10",
        system_id="nrm-simulator",
        reason="target-4xx: rejected",
    )
    item = repository.load_fallout(db_conn, fallout_id)
    assert item is not None
    assert item["state"] == "open"
    assert item["instruction_id"] == "instr-1"
    assert repository.resolve_open_fallout(db_conn, "instr-1") is True
    item = repository.load_fallout(db_conn, fallout_id)
    assert item is not None and item["state"] == "resolved"
    # Already resolved → the guard refuses (no double resolve).
    assert repository.resolve_open_fallout(db_conn, "instr-1") is False
    total, page = repository.list_fallout(
        db_conn,
        state="resolved",
        order_id=None,
        order_item_id=None,
        instruction_id="instr-1",
        offset=0,
        limit=10,
    )
    assert total == 1
    assert page[0]["id"] == fallout_id


# --------------------------------------------------------------------------
# Shared outbox publish tail (task 2.7, design §D row 6)
# --------------------------------------------------------------------------


class _RecordingPublisher:
    """Records published envelope ids; optionally runs a hook per publish."""

    def __init__(self, published: list[str], on_publish: Any = None) -> None:
        self.published = published
        self.on_publish = on_publish

    def publish(self, envelope: dict[str, Any]) -> None:
        self.published.append(str(envelope["id"]))
        if self.on_publish is not None:
            self.on_publish()


def test_publish_rows_resolves_publisher_per_row(
    db_conn: FakeDSQL, provider: Any
) -> None:
    """``events.publish_rows`` delegates to the shared ``OutboxBinding`` tail
    (py-common › The ten shared-tail emitters use the same publish-tail
    contract): the publisher factory is resolved **per row**, so the ``deps``
    swap between rows is honoured (the local loop resolved it once per call).
    """
    from galaxy_common.events import OutboxRow

    from billing_bridge import deps, events

    first_ids: list[str] = []
    second_ids: list[str] = []
    second = _RecordingPublisher(second_ids)
    first = _RecordingPublisher(
        first_ids, on_publish=lambda: deps.set_publisher(second)
    )
    deps.set_publisher(first)
    db_conn.seed(
        "billing_bridge_outbox",
        [
            {"id": "evt-1", "published_at": None, "payload": {}},
            {"id": "evt-2", "published_at": None, "payload": {}},
        ],
    )
    rows = [
        OutboxRow(id="evt-1", envelope={"id": "evt-1"}),
        OutboxRow(id="evt-2", envelope={"id": "evt-2"}),
    ]

    assert events.publish_rows(rows, provider=provider) is None

    assert first_ids == ["evt-1"]
    assert second_ids == ["evt-2"]
    by_id = {row["id"]: row for row in db_conn.tables["billing_bridge_outbox"]}
    assert by_id["evt-1"]["published_at"] is not None
    assert by_id["evt-2"]["published_at"] is not None


# --------------------------------------------------------------------------
# parameter binding (threat-model 7): values never reach the SQL text
# --------------------------------------------------------------------------


def test_filter_and_id_values_are_bound_parameters_never_interpolated(
    db_conn: FakeDSQL,
) -> None:
    """The ``state``/``kind``/``orderId``/``orderItemId``/``billingAccountId``
    filters and the ``{id}`` path values are bound parameters — the SQL text
    carries no user value (injection attempts through filters are inert)."""
    hostile = "oi-9' OR '1'='1"
    repository.list_instructions(
        db_conn,
        state="failed",
        kind="charge-start",
        order_id=hostile,
        order_item_id=hostile,
        billing_account_id=hostile,
        offset=0,
        limit=10,
    )
    for sql, params in db_conn.executed:
        assert hostile not in sql, "user value interpolated into SQL text"
        assert params is not None and hostile in params
    repository.load_instruction(db_conn, hostile)
    for sql, params in db_conn.executed:
        assert hostile not in sql
    assert db_conn.executed[-1][1] == (hostile,)


# --------------------------------------------------------------------------
# composed-statement goldens (task 3.6, design §E.1 / §E.3)
# --------------------------------------------------------------------------

#: Legacy statement texts captured from billing-bridge ``repository.py`` before
#: the Phase C SQL migration (2026-12-26). Every statement is now composed
#: through the ``galaxy_common.db`` helpers; these goldens prove the generated
#: SQL is byte-identical to the pre-migration text and pin it as a regression
#: net.

_INSTRUCTION_COLUMN_LIST = (
    "id, idempotency_key, kind, state, order_id, order_item_id, "
    "product_specification_id, billing_account_id, charge_start_date, "
    "system_id, external_charge_ref, attempts, last_error, confirmation_id, "
    "created_at, updated_at, sent_at, confirmed_at, cancelled_at, confirm_by"
)
_STATE_COLUMN_LIST = (
    "id, order_id, order_item_id, billing_account_id, state, "
    "last_transition_at, external_charge_ref, in_flight_instruction_id, "
    "in_flight_instruction_kind, created_at, updated_at"
)
_FALLOUT_COLUMN_LIST = (
    "id, instruction_id, order_id, order_item_id, system_id, reason, state, "
    "created_at, resolved_at"
)

_INSTRUCTION_COLUMN_TUPLE = (
    "id",
    "idempotency_key",
    "kind",
    "state",
    "order_id",
    "order_item_id",
    "product_specification_id",
    "billing_account_id",
    "charge_start_date",
    "system_id",
    "external_charge_ref",
    "attempts",
    "last_error",
    "confirmation_id",
    "created_at",
    "updated_at",
    "sent_at",
    "confirmed_at",
    "cancelled_at",
    "confirm_by",
)
_STATE_COLUMN_TUPLE = (
    "id",
    "order_id",
    "order_item_id",
    "billing_account_id",
    "state",
    "last_transition_at",
    "external_charge_ref",
    "in_flight_instruction_id",
    "in_flight_instruction_kind",
    "created_at",
    "updated_at",
)
_FALLOUT_COLUMN_TUPLE = (
    "id",
    "instruction_id",
    "order_id",
    "order_item_id",
    "system_id",
    "reason",
    "state",
    "created_at",
    "resolved_at",
)


def test_column_constants_are_identifier_tuples() -> None:
    """The three ``_*_COLUMNS`` constants are tuples of SQL identifiers — the
    Phase C target shape that feeds ``select_from`` (design §E.1(a)), and
    ``column_list`` over them reproduces the legacy comma-joined text."""
    assert repository._INSTRUCTION_COLUMNS == _INSTRUCTION_COLUMN_TUPLE
    assert repository._STATE_COLUMNS == _STATE_COLUMN_TUPLE
    assert repository._FALLOUT_COLUMNS == _FALLOUT_COLUMN_TUPLE
    assert column_list(*repository._INSTRUCTION_COLUMNS) == _INSTRUCTION_COLUMN_LIST
    assert column_list(*repository._STATE_COLUMNS) == _STATE_COLUMN_LIST
    assert column_list(*repository._FALLOUT_COLUMNS) == _FALLOUT_COLUMN_LIST


@pytest.mark.parametrize(
    ("constant", "expected"),
    [
        (
            "_SELECT_INSTRUCTION_BY_ID",
            f"SELECT {_INSTRUCTION_COLUMN_LIST} FROM billing_instruction WHERE id = %s",
        ),
        (
            "_SELECT_INSTRUCTION_BY_KEY",
            (
                f"SELECT {_INSTRUCTION_COLUMN_LIST} FROM billing_instruction "
                "WHERE idempotency_key = %s"
            ),
        ),
        (
            "_SELECT_INSTRUCTION_BY_EXTERNAL_REF",
            (
                f"SELECT {_INSTRUCTION_COLUMN_LIST} FROM billing_instruction "
                "WHERE external_charge_ref = %s ORDER BY created_at ASC"
            ),
        ),
        (
            "_SELECT_DUE",
            (
                f"SELECT {_INSTRUCTION_COLUMN_LIST} FROM billing_instruction "
                "WHERE state = ANY(%s) AND confirm_by <= %s ORDER BY confirm_by "
                "LIMIT %s"
            ),
        ),
        (
            "_SELECT_STATE_BY_ID",
            f"SELECT {_STATE_COLUMN_LIST} FROM billing_state WHERE id = %s",
        ),
        (
            "_SELECT_STATE_BY_GRAIN",
            (
                f"SELECT {_STATE_COLUMN_LIST} FROM billing_state "
                "WHERE order_id = %s AND order_item_id = %s"
            ),
        ),
        (
            "_SELECT_FALLOUT_BY_ID",
            f"SELECT {_FALLOUT_COLUMN_LIST} FROM billing_fallout WHERE id = %s",
        ),
    ],
)
def test_composed_select_goldens_byte_identical(constant: str, expected: str) -> None:
    assert getattr(repository, constant) == expected


def _executed_pair(db_conn: FakeDSQL, call: Any) -> tuple[str, str]:
    """Clear the fake's log, run one paged read, return (count SQL, page SQL)."""
    db_conn.executed.clear()
    call()
    assert len(db_conn.executed) == 2
    return db_conn.executed[0][0], db_conn.executed[1][0]


def test_composed_paged_instruction_goldens_byte_identical(
    db_conn: FakeDSQL,
) -> None:
    count_sql, page_sql = _executed_pair(
        db_conn,
        lambda: repository.list_instructions(
            db_conn,
            state=None,
            kind=None,
            order_id=None,
            order_item_id=None,
            billing_account_id=None,
            offset=0,
            limit=10,
        ),
    )
    assert count_sql == "SELECT COUNT(*) FROM billing_instruction"
    assert page_sql == (
        f"SELECT {_INSTRUCTION_COLUMN_LIST} FROM billing_instruction "
        "ORDER BY created_at DESC LIMIT %s OFFSET %s"
    )
    count_sql, page_sql = _executed_pair(
        db_conn,
        lambda: repository.list_instructions(
            db_conn,
            state="failed",
            kind="charge-stop",
            order_id="po-77",
            order_item_id="oi-9",
            billing_account_id="ba-77",
            offset=0,
            limit=10,
        ),
    )
    assert count_sql == (
        "SELECT COUNT(*) FROM billing_instruction WHERE state = %s AND "
        "kind = %s AND order_id = %s AND order_item_id = %s "
        "AND billing_account_id = %s"
    )
    assert page_sql == (
        f"SELECT {_INSTRUCTION_COLUMN_LIST} FROM billing_instruction "
        "WHERE state = %s AND kind = %s AND order_id = %s AND order_item_id = %s "
        "AND billing_account_id = %s ORDER BY created_at DESC LIMIT %s OFFSET %s"
    )


def test_composed_paged_state_goldens_byte_identical(db_conn: FakeDSQL) -> None:
    count_sql, page_sql = _executed_pair(
        db_conn,
        lambda: repository.list_states(
            db_conn,
            order_id=None,
            order_item_id=None,
            billing_account_id=None,
            state=None,
            offset=0,
            limit=10,
        ),
    )
    assert count_sql == "SELECT COUNT(*) FROM billing_state"
    assert page_sql == (
        f"SELECT {_STATE_COLUMN_LIST} FROM billing_state "
        "ORDER BY order_item_id ASC LIMIT %s OFFSET %s"
    )
    count_sql, page_sql = _executed_pair(
        db_conn,
        lambda: repository.list_states(
            db_conn,
            order_id="po-77",
            order_item_id="oi-9",
            billing_account_id="ba-77",
            state="active",
            offset=0,
            limit=10,
        ),
    )
    assert count_sql == (
        "SELECT COUNT(*) FROM billing_state WHERE order_id = %s AND "
        "order_item_id = %s AND billing_account_id = %s AND state = %s"
    )
    assert page_sql == (
        f"SELECT {_STATE_COLUMN_LIST} FROM billing_state WHERE order_id = %s AND "
        "order_item_id = %s AND billing_account_id = %s AND state = %s "
        "ORDER BY order_item_id ASC LIMIT %s OFFSET %s"
    )


def test_composed_paged_fallout_goldens_byte_identical(db_conn: FakeDSQL) -> None:
    count_sql, page_sql = _executed_pair(
        db_conn,
        lambda: repository.list_fallout(
            db_conn,
            state=None,
            order_id=None,
            order_item_id=None,
            instruction_id=None,
            offset=0,
            limit=10,
        ),
    )
    assert count_sql == "SELECT COUNT(*) FROM billing_fallout"
    assert page_sql == (
        f"SELECT {_FALLOUT_COLUMN_LIST} FROM billing_fallout "
        "ORDER BY created_at DESC LIMIT %s OFFSET %s"
    )
    count_sql, page_sql = _executed_pair(
        db_conn,
        lambda: repository.list_fallout(
            db_conn,
            state="resolved",
            order_id="po-77",
            order_item_id="oi-10",
            instruction_id="instr-1",
            offset=0,
            limit=10,
        ),
    )
    assert count_sql == (
        "SELECT COUNT(*) FROM billing_fallout WHERE state = %s AND "
        "order_id = %s AND order_item_id = %s AND instruction_id = %s"
    )
    assert page_sql == (
        f"SELECT {_FALLOUT_COLUMN_LIST} FROM billing_fallout WHERE state = %s AND "
        "order_id = %s AND order_item_id = %s AND instruction_id = %s "
        "ORDER BY created_at DESC LIMIT %s OFFSET %s"
    )
