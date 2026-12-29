"""Repository unit tests (task 2.3) — every work function against the
in-memory fake executor, including the threat-model T-1 pin: **every
filter/`fields=`/paging/`{id}` value is a bound parameter and never
interpolated into SQL text**.

Also covers the load-bearing semantics:

- owner-keyed list/count/unread (V-1: ``recipient_user_id`` always bound);
- single-statement read/mark-read carrying the recipient in the WHERE
  (V-2: a foreign id → None/False naturally, no select-then-check);
- notification inserts with UniqueViolation → skip-row (the authoritative
  dedup, D2 layer 2);
- checkpoint point-lookup + insert (ADR-0027);
- bounded retention DELETE loops (parameterized; ``DELETE``, never
  ``TRUNCATE``; checkpoints exempt — TM-3).
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from fakedb import FakeDSQL

from notifications import repository


def _rule(name: str = "rule-1", **overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "name": name,
        "category": "jeopardy",
        "trigger_kind": "event",
        "event_types": ["PlanJeopardyRaisedEvent"],
        "payload_filter": {},
        "sweep_window_days": None,
        "channels": ["in-app"],
        "recipient_specifiers": [{"kind": "projectPm"}],
        "severity": "warning",
        "in_app_title_template": "t",
        "in_app_body_template": "b",
        "email_subject_template": "s",
        "email_body_template": "e",
        "enabled": True,
    }
    base.update(overrides)
    return base


def _notification_row(
    source: str, recipient: str, channel: str = "in-app"
) -> dict[str, object]:
    return {
        "recipient_user_id": recipient,
        "channel": channel,
        "category": "jeopardy",
        "severity": "warning",
        "title": "title",
        "body": "body",
        "rule_id": str(uuid.uuid4()),
        "rule_name": "rule-1",
        "order_id": "po-1",
        "project_id": None,
        "task_id": None,
        "task_title": None,
        "task_due_date": None,
        "source_event_id": source,
        "correlation_id": "corr-1",
        "recipient_email": "r@example.internal" if channel == "email" else None,
        "state": "unread",
        "delivery_state": "pending" if channel == "email" else None,
        "delivery_last_error": None,
        "delivery_updated_at": None,
    }


# --------------------------------------------------------------------------
# Rules
# --------------------------------------------------------------------------


def test_insert_and_get_rule_round_trip(fake_db: FakeDSQL, tx) -> None:
    def work(conn: object) -> dict[str, object]:
        return repository.insert_rule(conn, _rule())  # type: ignore[arg-type]

    stored = tx(work)
    assert stored["name"] == "rule-1"
    assert stored["event_types"] == ["PlanJeopardyRaisedEvent"]
    assert stored["channels"] == ["in-app"]
    assert stored["recipient_specifiers"] == [{"kind": "projectPm"}]
    assert stored["enabled"] is True


def test_duplicate_rule_name_raises_the_conflict(fake_db: FakeDSQL, tx) -> None:
    def work(conn: object) -> None:
        repository.insert_rule(conn, _rule("dup"))  # type: ignore[arg-type]
        with pytest.raises(repository.RuleNameConflictError):
            repository.insert_rule(conn, _rule("dup"))  # type: ignore[arg-type]

    tx(work)


def test_list_rules_filters_and_pages(fake_db: FakeDSQL, tx) -> None:
    def work(conn: object) -> tuple[int, int]:
        for index in range(5):
            repository.insert_rule(  # type: ignore[arg-type]
                conn, _rule(f"rule-{index}", enabled=index % 2 == 0)
            )
        enabled, total_enabled = repository.list_rules(conn, enabled=True)
        _all_rules, total = repository.list_rules(conn)
        by_category, _ = repository.list_rules(conn, category="jeopardy")
        page, _ = repository.list_rules(conn, offset=2, limit=2)
        return total_enabled, total, len(enabled), len(by_category), len(page)  # type: ignore[return-value]

    total_enabled, total, n_enabled, n_category, n_page = tx(work)
    assert total == 5
    assert total_enabled == 3
    assert n_enabled == 3
    assert n_category == 5
    assert n_page == 2


# --------------------------------------------------------------------------
# Notifications — owner-keyed reads (V-1/V-2)
# --------------------------------------------------------------------------


def test_list_notifications_is_owner_keyed(fake_db: FakeDSQL, tx) -> None:
    def work(conn: object) -> tuple[list[object], int, list[object]]:
        repository.insert_notification(conn, _notification_row("ev-1", "pm-1"))  # type: ignore[arg-type]
        repository.insert_notification(conn, _notification_row("ev-2", "pm-2"))  # type: ignore[arg-type]
        mine, total = repository.list_notifications(conn, "pm-1")
        theirs, _ = repository.list_notifications(conn, "pm-2")
        return mine, total, theirs  # type: ignore[return-value]

    mine, total, theirs = tx(work)
    assert len(mine) == 1
    assert mine[0]["recipient_user_id"] == "pm-1"
    assert total == 1
    assert len(theirs) == 1


def test_list_notifications_filters_and_sorts_newest_first(
    fake_db: FakeDSQL, tx
) -> None:
    base = datetime.now(UTC)

    def work(conn: object) -> tuple[int, int, int, int, int]:
        repository.insert_notification(conn, _notification_row("ev-1", "pm-1"))  # type: ignore[arg-type]
        fake_db.tables["notification"][0]["created_at"] = base
        repository.insert_notification(conn, _notification_row("ev-2", "pm-1"))  # type: ignore[arg-type]
        fake_db.tables["notification"][1]["created_at"] = base + timedelta(seconds=5)
        unread_rows, _ = repository.list_notifications(conn, "pm-1", unread=True)
        all_rows, total = repository.list_notifications(conn, "pm-1")
        # Newest first: the second insert sorts before the first.
        assert all_rows[0]["source_event_id"] == "ev-2"
        by_category, _ = repository.list_notifications(
            conn, "pm-1", category="jeopardy"
        )
        by_order, _ = repository.list_notifications(conn, "pm-1", order_id="po-1")
        other_order, _ = repository.list_notifications(conn, "pm-1", order_id="po-9")
        return (
            len(unread_rows),
            total,
            len(by_category),
            len(by_order),
            len(other_order),
        )

    unread, total, by_category, by_order, other_order = tx(work)
    assert unread == 2
    assert total == 2
    assert by_category == 2
    assert by_order == 2
    assert other_order == 0


def test_email_rows_are_excluded_from_the_user_list(fake_db: FakeDSQL, tx) -> None:
    def work(conn: object) -> int:
        repository.insert_notification(conn, _notification_row("ev-1", "pm-1"))  # type: ignore[arg-type]
        repository.insert_notification(conn, _notification_row("ev-1", "pm-1", "email"))  # type: ignore[arg-type]
        rows, _ = repository.list_notifications(conn, "pm-1")
        return len(rows)

    assert tx(work) == 1


def test_get_notification_foreign_id_returns_none(fake_db: FakeDSQL, tx) -> None:
    """V-2: the single statement carries the recipient — a foreign id 404s
    naturally (no select-then-check TOCTOU)."""

    def work(conn: object) -> tuple[object, object]:
        repository.insert_notification(conn, _notification_row("ev-1", "pm-1"))  # type: ignore[arg-type]
        mine = repository.get_notification(conn, _last_id(conn), "pm-1")
        foreign = repository.get_notification(conn, _last_id(conn), "pm-2")
        return mine, foreign

    mine, foreign = tx(work)
    assert mine is not None
    assert foreign is None


def _last_id(conn: object) -> str:
    rows = conn.tables["notification"]  # type: ignore[attr-defined]
    return str(rows[-1]["id"])


def test_mark_read_is_idempotent_state_set(fake_db: FakeDSQL, tx) -> None:
    def work(conn: object) -> tuple[bool, bool, str]:
        repository.insert_notification(conn, _notification_row("ev-1", "pm-1"))  # type: ignore[arg-type]
        notification_id = _last_id(conn)
        first = repository.mark_read(conn, notification_id, "pm-1")
        second = repository.mark_read(conn, notification_id, "pm-1")
        row = repository.get_notification(conn, notification_id, "pm-1")
        return first, second, str(row["state"])  # type: ignore[union-attr]

    first, second, state = tx(work)
    assert first is True
    assert second is False  # already read — publishes nothing, changes nothing
    assert state == "read"


def test_mark_read_foreign_id_marks_nothing(fake_db: FakeDSQL, tx) -> None:
    def work(conn: object) -> tuple[bool, object]:
        repository.insert_notification(conn, _notification_row("ev-1", "pm-1"))  # type: ignore[arg-type]
        notification_id = _last_id(conn)
        transitioned = repository.mark_read(conn, notification_id, "pm-2")
        row = repository.get_notification(conn, notification_id, "pm-2")
        return transitioned, row

    transitioned, row = tx(work)
    assert transitioned is False
    assert row is None


def test_unique_key_dedups_inserts_skip_not_retry(fake_db: FakeDSQL, tx) -> None:
    """The authoritative dedup (D2 layer 2): a second insert for the same
    (source, recipient, channel) returns None (skip-row), never raises."""

    def work(conn: object) -> tuple[object, object]:
        first = repository.insert_notification(conn, _notification_row("ev-1", "pm-1"))  # type: ignore[arg-type]
        second = repository.insert_notification(conn, _notification_row("ev-1", "pm-1"))  # type: ignore[arg-type]
        # A different channel for the same source is a distinct row.
        email = repository.insert_notification(
            conn, _notification_row("ev-1", "pm-1", "email")
        )  # type: ignore[arg-type]
        return first, (second, email)  # type: ignore[return-value]

    first, (second, email) = tx(work)
    assert first is not None
    assert second is None  # the redelivery inserts nothing
    assert email is not None


def test_unread_count_is_owner_keyed(fake_db: FakeDSQL, tx) -> None:
    def work(conn: object) -> tuple[int, int]:
        repository.insert_notification(conn, _notification_row("ev-1", "pm-1"))  # type: ignore[arg-type]
        first_id = _last_id(conn)
        repository.insert_notification(conn, _notification_row("ev-2", "pm-1"))  # type: ignore[arg-type]
        repository.insert_notification(conn, _notification_row("ev-3", "pm-2"))  # type: ignore[arg-type]
        repository.mark_read(conn, first_id, "pm-1")
        return (
            repository.count_unread(conn, "pm-1"),
            repository.count_unread(conn, "pm-2"),
        )

    pm1, pm2 = tx(work)
    assert pm1 == 1
    assert pm2 == 1


def test_email_sibling_lookup(fake_db: FakeDSQL, tx) -> None:
    def work(conn: object) -> object:
        repository.insert_notification(conn, _notification_row("ev-1", "pm-1"))  # type: ignore[arg-type]
        repository.insert_notification(conn, _notification_row("ev-1", "pm-1", "email"))  # type: ignore[arg-type]
        return repository.get_email_sibling(conn, "ev-1", "pm-1")

    sibling = tx(work)
    assert sibling is not None
    assert sibling["channel"] == "email"
    assert sibling["delivery_state"] == "pending"


# --------------------------------------------------------------------------
# Unresolved records
# --------------------------------------------------------------------------


def test_insert_and_list_unresolved(fake_db: FakeDSQL, tx) -> None:
    def work(conn: object) -> tuple[int, int]:
        repository.insert_unresolved(  # type: ignore[arg-type]
            conn,
            {
                "rule_id": str(uuid.uuid4()),
                "rule_name": "task-due-owner",
                "category": "task-due",
                "source_ref": "sweep:t-1:task-due:2026-12-20",
                "specifier_kind": "taskOwner",
                "specifier_value": None,
                "detail": "task t-1 carries no owner",
            },
        )
        rows, total = repository.list_unresolved(conn)
        by_rule, _ = repository.list_unresolved(conn, rule_id=rows[0]["rule_id"])
        return total, len(by_rule)

    total, by_rule = tx(work)
    assert total == 1
    assert by_rule == 1


# --------------------------------------------------------------------------
# Deliveries
# --------------------------------------------------------------------------


def test_delivery_list_and_attempt_history(fake_db: FakeDSQL, tx) -> None:
    def work(conn: object) -> tuple[int, int, list[object]]:
        repository.insert_notification(
            conn, _notification_row("ev-1", "ops-1", "email")
        )  # type: ignore[arg-type]
        delivery_id = _last_id(conn)
        fake_db.tables["notification"][0]["delivery_state"] = "failed"
        repository.insert_delivery_attempt(
            conn, delivery_id, 1, "auto", "failed", error_reason="boom"
        )  # type: ignore[arg-type]
        repository.insert_delivery_attempt(
            conn, delivery_id, 2, "auto", "failed", error_reason="boom"
        )  # type: ignore[arg-type]
        failed, total = repository.list_deliveries(conn, state="failed")
        sent, _ = repository.list_deliveries(conn, state="sent")
        attempts = repository.list_attempts(conn, delivery_id)
        return total, len(failed), attempts, len(sent)  # type: ignore[return-value]

    total, failed, attempts, sent_count = tx(work)  # type: ignore[misc]
    assert total == 1
    assert failed == 1
    assert sent_count == 0
    assert len(attempts) == 2
    assert attempts[0]["attempt_no"] == 1


def test_update_delivery_outcome_mirrors_the_sibling(fake_db: FakeDSQL, tx) -> None:
    def work(conn: object) -> tuple[bool, object, object]:
        repository.insert_notification(conn, _notification_row("ev-1", "ops-1"))  # type: ignore[arg-type]
        repository.insert_notification(
            conn, _notification_row("ev-1", "ops-1", "email")
        )  # type: ignore[arg-type]
        delivery_id = _last_id(conn)
        transitioned = repository.update_delivery_outcome(  # type: ignore[arg-type]
            conn, delivery_id, "failed", last_error="boom"
        )
        email_row = repository.get_delivery(conn, delivery_id)
        sibling = repository.get_email_sibling(conn, "ev-1", "ops-1")
        return transitioned, email_row, sibling  # type: ignore[return-value]

    transitioned, email_row, sibling = tx(work)
    assert transitioned is True
    assert email_row["delivery_state"] == "failed"
    # The in-app sibling mirrors the FULL outcome (RC-N1: the read surface
    # reads the summary from the in-app row — state + last error + time).
    assert sibling is not None
    assert sibling["delivery_state"] == "failed"
    assert sibling["delivery_last_error"] == "boom"
    assert sibling["delivery_updated_at"] is not None


def test_list_pending_email_rows_returns_only_stranded_rows(
    fake_db: FakeDSQL, tx
) -> None:
    """RC-N2 recovery lookup: only the source's email rows still ``pending``
    are returned — ``sent``/``failed`` rows and in-app rows never are."""

    def work(conn: object) -> tuple[list[object], list[object]]:
        repository.insert_notification(
            conn, _notification_row("ev-1", "ops-1", "email")
        )  # type: ignore[arg-type]
        ev1_email = _last_id(conn)
        repository.insert_notification(
            conn, _notification_row("ev-2", "ops-1", "email")
        )  # type: ignore[arg-type]
        # ev-1's email row reaches a terminal state (sent); ev-2 stays pending.
        repository.update_delivery_outcome(conn, ev1_email, "sent", last_error=None)  # type: ignore[arg-type]
        repository.insert_notification(conn, _notification_row("ev-1", "ops-1"))  # type: ignore[arg-type]  # an in-app row for ev-1
        return (
            repository.list_pending_email_rows(conn, "ev-1"),  # type: ignore[arg-type]
            repository.list_pending_email_rows(conn, "ev-2"),  # type: ignore[arg-type]
        )

    ev1_pending, ev2_pending = tx(work)
    assert ev1_pending == []  # the sent row + the in-app row are excluded
    assert len(ev2_pending) == 1
    assert ev2_pending[0]["delivery_state"] == "pending"


def test_list_attempts_for_deliveries_batches_the_page(fake_db: FakeDSQL, tx) -> None:
    """RC-N4: one ``WHERE delivery_id IN (…)`` query fetches the whole page's
    attempt history, grouped per delivery (oldest first within each)."""
    first = str(uuid.uuid4())
    second = str(uuid.uuid4())
    row: dict[str, object] = {
        "id": first,
        "recipient_user_id": "ops-1",
        "channel": "email",
        "category": "po-sent",
        "severity": "info",
        "title": "t",
        "body": "b",
        "rule_id": str(uuid.uuid4()),
        "rule_name": None,
        "order_id": None,
        "project_id": None,
        "task_id": None,
        "task_title": None,
        "task_due_date": None,
        "source_event_id": "ev-1",
        "correlation_id": "c",
        "recipient_email": "ops-1@example.internal",
        "state": "unread",
        "delivery_state": "failed",
        "delivery_last_error": "boom",
        "delivery_updated_at": None,
        "created_at": datetime.now(UTC),
        "read_at": None,
        "updated_at": datetime.now(UTC),
    }
    fake_db.tables.setdefault("notification", []).extend(
        [row, dict(row, id=second, source_event_id="ev-2")]
    )

    def work(conn: object) -> tuple[dict[str, list[object]], int]:
        repository.insert_delivery_attempt(
            conn, first, 1, "auto", "failed", error_reason="boom"
        )  # type: ignore[arg-type]
        repository.insert_delivery_attempt(conn, second, 1, "auto", "sent")  # type: ignore[arg-type]
        repository.insert_delivery_attempt(
            conn, first, 2, "resend", "sent", operator_user_id="ops"
        )  # type: ignore[arg-type]
        grouped = repository.list_attempts_for_deliveries(conn, [first, second])  # type: ignore[arg-type]
        queries = len(fake_db.sql_for("FROM notification_delivery_attempt"))
        return grouped, queries  # type: ignore[return-value]

    grouped, queries = tx(work)
    assert queries == 1  # ONE batched query for the whole page
    assert len(grouped[first]) == 2
    assert [a["attempt_no"] for a in grouped[first]] == [1, 2]
    assert grouped[first][1]["kind"] == "resend"
    assert len(grouped[second]) == 1
    assert grouped[second][0]["status"] == "sent"
    # An empty page issues no query at all.
    before = len(fake_db.sql_for("FROM notification_delivery_attempt"))

    def work_empty(conn: object) -> dict[object, object]:
        return repository.list_attempts_for_deliveries(conn, [])  # type: ignore[arg-type]

    assert tx(work_empty) == {}
    assert len(fake_db.sql_for("FROM notification_delivery_attempt")) == before


# --------------------------------------------------------------------------
# Checkpoints (ADR-0027)
# --------------------------------------------------------------------------


def test_checkpoint_lookup_and_insert(fake_db: FakeDSQL, tx) -> None:
    due = date(2026, 12, 20)

    def work(conn: object) -> tuple[bool, bool, bool]:
        before = repository.checkpoint_exists(conn, "t-1", "task-due", due)
        inserted = repository.insert_checkpoint(conn, "t-1", "task-due", due)
        after = repository.checkpoint_exists(conn, "t-1", "task-due", due)
        other_category = repository.checkpoint_exists(conn, "t-1", "overdue", due)
        return before, (inserted, after, other_category)  # type: ignore[return-value]

    before, (inserted, after, other_category) = tx(work)
    assert before is False
    assert inserted is True
    assert after is True
    assert other_category is False


def test_checkpoint_unique_key_skips_a_duplicate_insert(fake_db: FakeDSQL, tx) -> None:
    due = date(2026, 12, 20)

    def work(conn: object) -> tuple[bool, bool]:
        repository.insert_checkpoint(conn, "t-1", "task-due", due)
        duplicate = repository.insert_checkpoint(conn, "t-1", "task-due", due)
        return True, duplicate

    _, duplicate = tx(work)
    assert duplicate is False  # the once-per-due-date guarantee


def test_retire_checkpoints_by_task(fake_db: FakeDSQL, tx) -> None:
    due = date(2026, 12, 20)

    def work(conn: object) -> tuple[int, bool]:
        repository.insert_checkpoint(conn, "t-1", "task-due", due)
        repository.insert_checkpoint(conn, "t-1", "overdue", due)
        repository.insert_checkpoint(conn, "t-2", "task-due", due)
        retired = repository.retire_checkpoints(conn, "t-1")
        remaining = repository.checkpoint_exists(conn, "t-2", "task-due", due)
        return retired, remaining

    retired, remaining = tx(work)
    assert retired == 2
    assert remaining is True


# --------------------------------------------------------------------------
# Retention (TM-3)
# --------------------------------------------------------------------------


def test_retention_tables_exclude_checkpoints() -> None:
    """TM-3: ``deadline_sweep_checkpoint`` is exempt from age-based deletion
    entirely."""
    assert "deadline_sweep_checkpoint" not in repository.RETENTION_TABLES
    assert "notification" in repository.RETENTION_TABLES
    assert "notification_delivery_attempt" in repository.RETENTION_TABLES
    assert "notification_unresolved_resolution" in repository.RETENTION_TABLES


def test_retention_delete_loop_terminates_at_zero(fake_db: FakeDSQL, tx) -> None:
    cutoff = datetime.now(UTC) - timedelta(days=180)

    def work(conn: object) -> tuple[int, int]:
        repository.insert_notification(conn, _notification_row("ev-old", "pm-1"))  # type: ignore[arg-type]
        # created_at is a DB-default column — age the stored row directly
        # (the real retention ages rows via the column default + time).
        fake_db.tables["notification"][0]["created_at"] = cutoff - timedelta(days=1)
        repository.insert_notification(conn, _notification_row("ev-new", "pm-1"))  # type: ignore[arg-type]
        first = repository.delete_older_than(conn, "notification", cutoff)
        second = repository.delete_older_than(conn, "notification", cutoff)
        return first, second

    first, second = tx(work)
    assert first == 1
    assert second == 0  # the loop terminates at 0 rows


def test_retention_rejects_non_retention_tables(fake_db: FakeDSQL, tx) -> None:
    cutoff = datetime.now(UTC) - timedelta(days=180)
    with pytest.raises(ValueError):
        repository.delete_older_than(
            conn=fake_db, table="deadline_sweep_checkpoint", cutoff=cutoff
        )  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        repository.delete_older_than(
            conn=fake_db, table="notification_rule", cutoff=cutoff
        )  # type: ignore[arg-type]


def test_retention_rejects_non_retention_table_before_any_sql(
    fake_db: FakeDSQL,
) -> None:
    """A table outside ``RETENTION_TABLES`` fails closed before any SQL text
    exists (task 8.1 verify / threat-model TM-3)."""
    cutoff = datetime.now(UTC) - timedelta(days=180)
    with pytest.raises(ValueError):
        repository.delete_older_than(
            conn=fake_db, table="deadline_sweep_checkpoint", cutoff=cutoff
        )  # type: ignore[arg-type]
    assert fake_db.executed == []


def test_retention_rejects_hostile_table_without_echo_and_no_sql(
    fake_db: FakeDSQL,
) -> None:
    """A hostile table identifier fails ``safe_identifier`` before any SQL and
    the rejected value is never echoed (threat-model R-2 / T-1)."""
    cutoff = datetime.now(UTC) - timedelta(days=180)
    hostile = "notification; DROP TABLE notification_rule"
    with pytest.raises(ValueError) as exc_info:
        repository.delete_older_than(conn=fake_db, table=hostile, cutoff=cutoff)  # type: ignore[arg-type]
    assert hostile not in str(exc_info.value)
    assert fake_db.executed == []


# --------------------------------------------------------------------------
# Composed-statement goldens (task 8.1 — design §E.0.5 / §E.1(b)/(g))
# --------------------------------------------------------------------------

#: The captured pre-migration retention DELETE statement per table.
_RETENTION_DELETE_GOLDENS: dict[str, str] = {
    "notification_delivery_attempt": (
        "DELETE FROM notification_delivery_attempt WHERE created_at < %s "
        "AND id IN (SELECT id FROM notification_delivery_attempt "
        "WHERE created_at < %s LIMIT %s)"
    ),
    "notification": (
        "DELETE FROM notification WHERE created_at < %s AND id IN "
        "(SELECT id FROM notification WHERE created_at < %s LIMIT %s)"
    ),
    "notification_unresolved_resolution": (
        "DELETE FROM notification_unresolved_resolution WHERE created_at < %s "
        "AND id IN (SELECT id FROM notification_unresolved_resolution "
        "WHERE created_at < %s LIMIT %s)"
    ),
}


@pytest.mark.parametrize("table", list(_RETENTION_DELETE_GOLDENS))
def test_golden_delete_older_than_sql_is_byte_identical(
    fake_db: FakeDSQL, tx, table: str
) -> None:
    """The composed retention DELETE equals the captured pre-migration
    statement byte-for-byte with ``(cutoff, cutoff, limit)`` bound in order."""
    cutoff = datetime.now(UTC) - timedelta(days=180)

    def work(conn: object) -> int:
        return repository.delete_older_than(  # type: ignore[arg-type]
            conn, table, cutoff, limit=25
        )

    tx(work)
    sql, params = fake_db.executed[-1]
    assert sql == _RETENTION_DELETE_GOLDENS[table]
    assert params == (cutoff, cutoff, 25)


# --------------------------------------------------------------------------
# Threat-model T-1: every value is a bound parameter, never interpolated
# --------------------------------------------------------------------------


def test_every_filter_value_is_a_bound_parameter(fake_db: FakeDSQL, tx) -> None:
    """T-1 pin: run every work function with hostile-looking values and
    prove the SQL text carries no value — only ``%s`` placeholders (the
    identifiers are the only interpolated text, and they are fixed literals
    or validated)."""
    hostile_id = "'; DROP TABLE notification; --"
    hostile_filter = "jeopardy' OR '1'='1"
    hostile_recipient = "pm-1' UNION SELECT * FROM notification_rule; --"

    def work(conn: object) -> None:
        repository.list_rules(conn, enabled=True, category=hostile_filter)  # type: ignore[arg-type]
        repository.get_rule(conn, hostile_id)  # type: ignore[arg-type]
        repository.get_rule_by_name(conn, hostile_filter)  # type: ignore[arg-type]
        repository.list_notifications(  # type: ignore[arg-type]
            conn,
            hostile_recipient,
            unread=True,
            category=hostile_filter,
            order_id=hostile_id,
            offset=0,
            limit=10,
        )
        repository.count_unread(conn, hostile_recipient)  # type: ignore[arg-type]
        repository.get_notification(conn, hostile_id, hostile_recipient)  # type: ignore[arg-type]
        repository.get_email_sibling(conn, hostile_id, hostile_recipient)  # type: ignore[arg-type]
        repository.mark_read(conn, hostile_id, hostile_recipient)  # type: ignore[arg-type]
        repository.list_deliveries(  # type: ignore[arg-type]
            conn,
            state="failed",
            recipient_user_id=hostile_recipient,
            order_id=hostile_id,
        )
        repository.get_delivery(conn, hostile_id)  # type: ignore[arg-type]
        repository.list_attempts(conn, hostile_id)  # type: ignore[arg-type]
        repository.list_unresolved(conn, rule_id=hostile_id, category=hostile_filter)  # type: ignore[arg-type]
        repository.checkpoint_exists(conn, hostile_id, "task-due", date(2026, 1, 1))  # type: ignore[arg-type]
        repository.retire_checkpoints(conn, hostile_id)  # type: ignore[arg-type]

    tx(work)
    for sql, params in fake_db.executed:
        # No hostile value ever appears in the SQL text…
        assert "DROP TABLE" not in sql
        assert "UNION SELECT" not in sql
        assert hostile_filter not in sql
        assert hostile_recipient not in sql
        # …every value rides the bound-parameter tuple.
        if params:
            assert "%s" in sql
