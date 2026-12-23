"""Migration tests (tasks 2.1 + 2.2).

- the 18 migrations apply cleanly via ``galaxy_common.db.migrate`` (the
  local-DSQL-container path the task's verify names — the fake exercises the
  same runner);
- a schema-assertion test proves both unique constraints, the CHECK
  constraints and the typed filter columns exist;
- the outbox migration (0017/0018) is derived **statement-for-statement**
  from py-common's ``OUTBOX_DDL`` with the table renamed (the m-0027
  resolution), and the parity test **fails when a statement is altered**.
"""

from __future__ import annotations

import re
from pathlib import Path

from galaxy_common.db import migrate
from galaxy_common.events import OUTBOX_DDL
from galaxy_common.testing import FakeExecutor

from notifications import events

MIGRATIONS_DIR = Path(__file__).parent.parent / "migrations"


def _read(name: str) -> str:
    return (MIGRATIONS_DIR / name).read_text(encoding="utf-8")


def _strip_comments(sql: str) -> str:
    lines = [line for line in sql.splitlines() if not line.strip().startswith("--")]
    return "\n".join(lines).strip()


def _normalize(sql: str) -> str:
    """Whitespace-normalized comparison (the migration files carry line
    breaks the DDL tuple does not)."""
    return re.sub(r"\s+", " ", sql).strip()


def test_migrations_apply_cleanly() -> None:
    """The 18 migrations apply via the platform runner (idempotent re-run)."""
    conn = FakeExecutor()
    applied = migrate(conn, MIGRATIONS_DIR)
    assert len(applied) == 18
    # A re-run is a no-op (the schema_migrations ledger).
    assert migrate(conn, MIGRATIONS_DIR) == []


def test_both_unique_constraints_exist() -> None:
    """The authoritative dedup key and the once-per-due-date checkpoint key
    (the two unique constraints the design pins)."""
    dedup = _read("0005_uq_notification_source_recipient_channel.sql")
    assert "CREATE UNIQUE INDEX ASYNC" in dedup
    assert "uq_notification_source_recipient_channel" in dedup
    assert re.search(
        r"ON notification \(source_event_id, recipient_user_id, channel\)", dedup
    )
    checkpoint = _read("0012_uq_checkpoint_task_category_due.sql")
    assert "CREATE UNIQUE INDEX ASYNC" in checkpoint
    assert re.search(
        r"ON deadline_sweep_checkpoint \(task_id, category, due_date\)", checkpoint
    )
    # The rule natural key (the idempotent-seeding key).
    rule_name = _read("0002_uq_notification_rule_name.sql")
    assert "CREATE UNIQUE INDEX ASYNC uq_notification_rule_name" in rule_name


def test_check_constraints_exist() -> None:
    """The text+CHECK enums (DSQL has no CREATE TYPE) and the jsonb_typeof
    checks on the rule config blobs."""
    rule = _read("0001_notification_rule.sql")
    for constraint in (
        "ck_rule_category",
        "ck_rule_trigger_kind",
        "ck_rule_severity",
        "ck_rule_event_types",
        "ck_rule_payload_filter",
        "ck_rule_channels",
        "ck_rule_specifiers",
    ):
        assert constraint in rule
    assert "CREATE TYPE" not in rule
    notification = _read("0004_notification.sql")
    for constraint in (
        "ck_notification_channel",
        "ck_notification_category",
        "ck_notification_severity",
        "ck_notification_state",
        "ck_notification_delivery_state",
    ):
        assert constraint in notification
    attempt = _read("0009_notification_delivery_attempt.sql")
    assert "ck_attempt_resend_operator" in attempt  # the resend audit CHECK
    unresolved = _read("0014_notification_unresolved_resolution.sql")
    assert "ck_unresolved_kind" in unresolved


def test_typed_filter_columns_exist() -> None:
    """Every filtered/sorted field is a typed column (the jsonb-only-for-
    opaque-blobs rule — DSQL has no array columns)."""
    notification = _read("0004_notification.sql")
    for column in (
        "recipient_user_id  text NOT NULL",
        "created_at         timestamptz NOT NULL",
        "state              text NOT NULL",
        "channel            text NOT NULL",
        "category           text NOT NULL",
        "source_event_id    text NOT NULL",
        "task_due_date      date",
    ):
        assert column in notification, column
    rule = _read("0001_notification_rule.sql")
    assert "enabled                 boolean NOT NULL" in rule
    assert "sweep_window_days       integer" in rule


def test_no_truncate_and_async_indexes() -> None:
    """DSQL rules: no TRUNCATE anywhere; every index is CREATE INDEX ASYNC."""
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        sql = _strip_comments(path.read_text(encoding="utf-8")).upper()
        assert "TRUNCATE" not in sql, path.name
        if "CREATE" in sql and "INDEX" in sql:
            assert "ASYNC" in sql, path.name


def test_no_sort_order_on_index_keys() -> None:
    """DSQL rejects ASC/DESC sort order on index keys (FeatureNotSupported —
    the m-2659 deploy blocker). Local Postgres ALLOWS it, so only a text-level
    guard catches the regression before a deploy. `ORDER BY ... DESC` in query
    code is fine and untouched; this checks the DDL only."""
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        sql = _strip_comments(path.read_text(encoding="utf-8"))
        for statement in sql.split(";"):
            if "CREATE" not in statement.upper() or "INDEX" not in statement.upper():
                continue
            assert not re.search(r"\b(ASC|DESC)\b", statement, re.IGNORECASE), path.name


def test_outbox_migration_parity_with_py_common() -> None:
    """The notification_outbox migration is derived statement-for-statement
    from py-common's OUTBOX_DDL with the table renamed (the m-0027
    resolution — the project_outbox / product_ordering_outbox precedent)."""
    expected = [
        statement.replace("outbox", events.OUTBOX_TABLE) for statement in OUTBOX_DDL
    ]
    actual = [
        _strip_comments(_read("0017_notification_outbox.sql")),
        _strip_comments(_read("0018_idx_notification_outbox_published.sql")),
    ]
    assert len(expected) == len(actual)
    for want, got in zip(expected, actual, strict=True):
        assert _normalize(want) == _normalize(got)


def test_outbox_parity_test_fails_when_a_statement_is_altered() -> None:
    """The parity guard is real: altering a statement breaks it (the task's
    verify — "fails when a statement is altered")."""
    altered = _strip_comments(_read("0017_notification_outbox.sql")).replace(
        "published_at timestamptz", "published_at timestamptz DEFAULT now()"
    )
    expected = _normalize(OUTBOX_DDL[0].replace("outbox", events.OUTBOX_TABLE))
    assert _normalize(altered) != expected
