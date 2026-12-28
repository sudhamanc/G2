"""DSQL data access for the notifications component (design › Data model).

Parameterized SQL work functions for :func:`galaxy_common.db.transaction` —
every statement composed through the validated helpers
(:func:`galaxy_common.db.select_from` / :func:`count_from` /
:func:`insert_into` / :func:`update_from` / :func:`delete_from`), every value
a ``%s``-bound parameter, never interpolated (threat-model T-1 — pinned by
test).

The load-bearing access patterns:

- **owner-keyed reads** — every user-surface query carries
  ``recipient_user_id = %s`` bound from the **verified token subject** (V-1:
  never from a header or body field);
- **single-statement read/mark-read** — ``recipient_user_id = <subject>`` in
  the WHERE clause: a foreign id 404s naturally, no select-then-check TOCTOU
  (V-2);
- **notification inserts** — the unique key
  ``(source_event_id, recipient_user_id, channel)`` is the authoritative
  dedup: UniqueViolation → **skip-row** semantics (return ``None``, the
  transaction continues), never a retry;
- **checkpoint point-lookup + insert** inside the same transaction as the
  task's notifications (ADR-0027);
- **bounded retention** — ``DELETE ... LIMIT`` loops (parameterized;
  ``DELETE``, never ``TRUNCATE``).

OCC: :func:`galaxy_common.db.transaction` retries serialization conflicts
(``40001``/``OC000``) with jittered backoff ≤ 5 attempts; UniqueViolation and
FK violations are **non-retryable** (they propagate to the call site, which
maps them to their outcomes: skip or 409).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from datetime import date, datetime
from typing import Any

import psycopg.errors
from galaxy_common.db import (
    Executor,
    count_from,
    delete_from,
    insert_into,
    safe_identifier,
    select_from,
    update_from,
)

from notifications.events import OUTBOX_TABLE

__all__ = [
    "RuleNameConflictError",
    "checkpoint_exists",
    "count_marked_outbox",
    "count_unread",
    "delete_older_than",
    "get_notification",
    "get_rule",
    "get_rule_by_name",
    "insert_checkpoint",
    "insert_delivery_attempt",
    "insert_notification",
    "insert_rule",
    "insert_unresolved",
    "list_attempts",
    "list_attempts_for_deliveries",
    "list_deliveries",
    "list_notifications",
    "list_pending_email_rows",
    "list_rules",
    "list_unresolved",
    "load_enabled_rules",
    "mark_read",
    "retire_checkpoints",
    "row_to_rule",
    "row_to_unresolved",
    "select_unpublished_outbox",
    "update_delivery_outcome",
    "update_rule",
]

#: The rule table's column order (the insert shape).
_RULE_COLUMNS = (
    "name",
    "category",
    "trigger_kind",
    "event_types",
    "payload_filter",
    "sweep_window_days",
    "channels",
    "recipient_specifiers",
    "severity",
    "in_app_title_template",
    "in_app_body_template",
    "email_subject_template",
    "email_body_template",
    "enabled",
)

#: The notification table's column order (the insert shape).
_NOTIFICATION_COLUMNS = (
    "recipient_user_id",
    "channel",
    "category",
    "severity",
    "title",
    "body",
    "rule_id",
    "rule_name",
    "order_id",
    "project_id",
    "task_id",
    "task_title",
    "task_due_date",
    "source_event_id",
    "correlation_id",
    "recipient_email",
    "state",
    "delivery_state",
    "delivery_last_error",
    "delivery_updated_at",
)

_RULE_SELECT_COLUMNS = (
    "id",
    "name",
    "category",
    "trigger_kind",
    "event_types",
    "payload_filter",
    "sweep_window_days",
    "channels",
    "recipient_specifiers",
    "severity",
    "in_app_title_template",
    "in_app_body_template",
    "email_subject_template",
    "email_body_template",
    "enabled",
    "created_at",
    "updated_at",
)

_NOTIFICATION_SELECT_COLUMNS = (
    "id",
    "recipient_user_id",
    "channel",
    "category",
    "severity",
    "title",
    "body",
    "rule_id",
    "rule_name",
    "order_id",
    "project_id",
    "task_id",
    "task_title",
    "task_due_date",
    "source_event_id",
    "correlation_id",
    "recipient_email",
    "state",
    "delivery_state",
    "delivery_last_error",
    "delivery_updated_at",
    "created_at",
    "read_at",
    "updated_at",
)

_UNRESOLVED_SELECT_COLUMNS = (
    "id",
    "rule_id",
    "rule_name",
    "category",
    "source_ref",
    "specifier_kind",
    "specifier_value",
    "detail",
    "created_at",
)


class RuleNameConflictError(Exception):
    """The rule ``name`` (the natural key) already exists — mapped to a TMF
    409 ``AlreadyExists`` by the rules write side (never a second rule)."""

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__("notification rule name already exists")


def _rows_of(result: Any) -> list[tuple[Any, ...]]:
    """Normalize an execute() result to rows (psycopg cursor or fake)."""
    fetchall = getattr(result, "fetchall", None)
    if callable(fetchall):
        return [tuple(row) for row in fetchall()]
    if result is None:
        return []
    if isinstance(result, (list, tuple)):
        return [tuple(row) for row in result]
    return []


def _rowcount_of(result: Any) -> int:
    """The affected-row count of an execute() result (psycopg cursor)."""
    rowcount = getattr(result, "rowcount", None)
    return int(rowcount) if isinstance(rowcount, int) else 0


def _json(value: Any) -> str:
    return json.dumps(value)


def _jsonb(value: Any) -> Any:
    """Normalize a jsonb column value: psycopg deserializes jsonb to Python
    objects on read (dict/list); a fake or a raw-text driver may hand back
    the JSON string — parse it then."""
    if isinstance(value, str):
        return json.loads(value)
    return value


def row_to_rule(row: Sequence[Any]) -> dict[str, Any]:
    """Map a ``notification_rule`` select row to its dict shape (jsonb config
    blobs decoded)."""
    return {
        "id": str(row[0]),
        "name": str(row[1]),
        "category": str(row[2]),
        "trigger_kind": str(row[3]),
        "event_types": _jsonb(row[4]) or [],
        "payload_filter": _jsonb(row[5]) or {},
        "sweep_window_days": row[6],
        "channels": _jsonb(row[7]) or [],
        "recipient_specifiers": _jsonb(row[8]) or [],
        "severity": str(row[9]),
        "in_app_title_template": str(row[10]),
        "in_app_body_template": str(row[11]),
        "email_subject_template": str(row[12]),
        "email_body_template": str(row[13]),
        "enabled": bool(row[14]),
        "created_at": row[15],
        "updated_at": row[16],
    }


def row_to_notification(row: Sequence[Any]) -> dict[str, Any]:
    """Map a ``notification`` select row to its dict shape."""
    return {
        "id": str(row[0]),
        "recipient_user_id": str(row[1]),
        "channel": str(row[2]),
        "category": str(row[3]),
        "severity": str(row[4]),
        "title": str(row[5]),
        "body": str(row[6]),
        "rule_id": str(row[7]),
        "rule_name": row[8],
        "order_id": row[9],
        "project_id": row[10],
        "task_id": row[11],
        "task_title": row[12],
        "task_due_date": row[13],
        "source_event_id": str(row[14]),
        "correlation_id": str(row[15]),
        "recipient_email": row[16],
        "state": str(row[17]),
        "delivery_state": row[18],
        "delivery_last_error": row[19],
        "delivery_updated_at": row[20],
        "created_at": row[21],
        "read_at": row[22],
        "updated_at": row[23],
    }


def row_to_unresolved(row: Sequence[Any]) -> dict[str, Any]:
    """Map a ``notification_unresolved_resolution`` select row to its dict."""
    return {
        "id": str(row[0]),
        "rule_id": str(row[1]),
        "rule_name": row[2],
        "category": str(row[3]),
        "source_ref": str(row[4]),
        "specifier_kind": str(row[5]),
        "specifier_value": row[6],
        "detail": row[7],
        "created_at": row[8],
    }


# --------------------------------------------------------------------------
# Rules
# --------------------------------------------------------------------------


def load_enabled_rules(conn: Executor) -> list[dict[str, Any]]:
    """The enabled rules, whole (D8 — per batch, no cache; a rule edit affects
    the next event with no deploy)."""
    sql = select_from(
        _RULE_SELECT_COLUMNS, "notification_rule", where=("enabled = %s",)
    )
    return [row_to_rule(row) for row in _rows_of(conn.execute(sql, (True,)))]


def list_rules(
    conn: Executor,
    *,
    enabled: bool | None = None,
    category: str | None = None,
    offset: int = 0,
    limit: int = 50,
) -> tuple[list[dict[str, Any]], int]:
    """One page of rules + the total count (filters bound as parameters)."""
    where: list[str] = []
    params: list[Any] = []
    if enabled is not None:
        where.append("enabled = %s")
        params.append(enabled)
    if category is not None:
        where.append("category = %s")
        params.append(category)
    where_clause = where or None
    total = int(
        _rows_of(
            conn.execute(
                count_from("notification_rule", where=where_clause), tuple(params)
            )
        )[0][0]
    )
    sql = select_from(
        _RULE_SELECT_COLUMNS,
        "notification_rule",
        where=where_clause,
        order_by=("created_at",),
        limit_offset=True,
    )
    rows = _rows_of(conn.execute(sql, (*params, limit, offset)))
    return [row_to_rule(row) for row in rows], total


def get_rule(conn: Executor, rule_id: str) -> dict[str, Any] | None:
    """The rule by id, or None."""
    sql = select_from(_RULE_SELECT_COLUMNS, "notification_rule", where=("id = %s",))
    rows = _rows_of(conn.execute(sql, (rule_id,)))
    return row_to_rule(rows[0]) if rows else None


def get_rule_by_name(conn: Executor, name: str) -> dict[str, Any] | None:
    """The rule by its natural key, or None."""
    sql = select_from(_RULE_SELECT_COLUMNS, "notification_rule", where=("name = %s",))
    rows = _rows_of(conn.execute(sql, (name,)))
    return row_to_rule(rows[0]) if rows else None


def _rule_insert_params(rule: dict[str, Any]) -> tuple[Any, ...]:
    return (
        rule["name"],
        rule["category"],
        rule["trigger_kind"],
        _json(rule.get("event_types") or []),
        _json(rule.get("payload_filter") or {}),
        rule.get("sweep_window_days"),
        _json(rule.get("channels") or []),
        _json(rule.get("recipient_specifiers") or []),
        rule["severity"],
        rule["in_app_title_template"],
        rule["in_app_body_template"],
        rule["email_subject_template"],
        rule["email_body_template"],
        bool(rule.get("enabled", True)),
    )


def insert_rule(conn: Executor, rule: dict[str, Any]) -> dict[str, Any]:
    """Insert one rule; return the stored row.

    A ``name`` collision (the unique index — the natural key) raises
    :class:`RuleNameConflictError` (the caller maps it to a TMF 409
    ``AlreadyExists`` naming the existing rule — never a second rule).
    """
    sql = insert_into("notification_rule", _RULE_COLUMNS)
    try:
        conn.execute(sql, _rule_insert_params(rule))
    except psycopg.errors.UniqueViolation:
        raise RuleNameConflictError(str(rule["name"])) from None
    stored = get_rule_by_name(conn, str(rule["name"]))
    if stored is None:  # pragma: no cover — defensive; the insert committed
        raise RuntimeError("rule insert did not commit")
    return stored


def update_rule(
    conn: Executor, rule_id: str, fields: dict[str, Any]
) -> dict[str, Any] | None:
    """Apply a merge patch to one rule; return the updated row or None when
    the id does not exist.

    ``fields`` carries the **patchable** columns only (the validation layer
    guarantees the set); ``updated_at`` is stamped here.
    """
    set_fragments: list[str] = []
    params: list[Any] = []
    for column in (
        "event_types",
        "payload_filter",
        "sweep_window_days",
        "channels",
        "recipient_specifiers",
        "severity",
        "in_app_title_template",
        "in_app_body_template",
        "email_subject_template",
        "email_body_template",
        "enabled",
    ):
        if column in fields:
            value = fields[column]
            if column in (
                "event_types",
                "payload_filter",
                "channels",
                "recipient_specifiers",
            ):
                value = _json(value)
            set_fragments.append(f"{column} = %s")
            params.append(value)
    if not set_fragments:
        return get_rule(conn, rule_id)
    set_fragments.append("updated_at = now()")
    sql = update_from(
        "notification_rule", set_fragments=tuple(set_fragments), where=("id = %s",)
    )
    result = conn.execute(sql, (*params, rule_id))
    if _rowcount_of(result) == 0:
        return None
    return get_rule(conn, rule_id)


# --------------------------------------------------------------------------
# Notifications (owner-keyed reads — V-1/V-2)
# --------------------------------------------------------------------------


def list_notifications(
    conn: Executor,
    recipient_user_id: str,
    *,
    unread: bool | None = None,
    category: str | None = None,
    order_id: str | None = None,
    offset: int = 0,
    limit: int = 50,
) -> tuple[list[dict[str, Any]], int]:
    """One page of the recipient's **in-app** notifications, newest first, +
    the total count.

    ``recipient_user_id`` is ALWAYS bound from the verified token subject
    (V-1) — the WHERE clause carries it on every query; there is no code path
    that lists another user's rows.
    """
    where: list[str] = ["recipient_user_id = %s", "channel = 'in-app'"]
    params: list[Any] = [recipient_user_id]
    if unread is True:
        where.append("state = 'unread'")
    elif unread is False:
        where.append("state = 'read'")
    if category is not None:
        where.append("category = %s")
        params.append(category)
    if order_id is not None:
        where.append("order_id = %s")
        params.append(order_id)
    where_clause = where
    total = int(
        _rows_of(
            conn.execute(count_from("notification", where=where_clause), tuple(params))
        )[0][0]
    )
    sql = select_from(
        _NOTIFICATION_SELECT_COLUMNS,
        "notification",
        where=where_clause,
        order_by=("created_at DESC",),
        limit_offset=True,
    )
    rows = _rows_of(conn.execute(sql, (*params, limit, offset)))
    return [row_to_notification(row) for row in rows], total


def count_unread(conn: Executor, recipient_user_id: str) -> int:
    """The recipient's unread in-app count (owner-keyed aggregate)."""
    sql = count_from(
        "notification",
        where=("recipient_user_id = %s", "channel = 'in-app'", "state = 'unread'"),
    )
    rows = _rows_of(conn.execute(sql, (recipient_user_id,)))
    return int(rows[0][0]) if rows else 0


def get_notification(
    conn: Executor, notification_id: str, recipient_user_id: str
) -> dict[str, Any] | None:
    """The notification by id **only when it belongs to the recipient** —
    the single statement carries ``recipient_user_id = <subject>`` in the
    WHERE clause (V-2): a foreign id returns None (→ 404, indistinguishable
    from missing) with no select-then-check TOCTOU window."""
    sql = select_from(
        _NOTIFICATION_SELECT_COLUMNS,
        "notification",
        where=("id = %s", "recipient_user_id = %s", "channel = 'in-app'"),
    )
    rows = _rows_of(conn.execute(sql, (notification_id, recipient_user_id)))
    return row_to_notification(rows[0]) if rows else None


def get_email_sibling(
    conn: Executor, source_event_id: str, recipient_user_id: str
) -> dict[str, Any] | None:
    """The sibling ``email``-channel row of the same (source, recipient).

    Diagnostic accessor only: the read surface (``GET /notification``) reads
    the ``emailDelivery`` summary from the **in-app row's own** delivery
    mirror (design › Data model — the outcome transaction mirrors the full
    outcome to the sibling), never via this per-row lookup."""
    sql = select_from(
        _NOTIFICATION_SELECT_COLUMNS,
        "notification",
        where=("source_event_id = %s", "recipient_user_id = %s", "channel = 'email'"),
    )
    rows = _rows_of(conn.execute(sql, (source_event_id, recipient_user_id)))
    return row_to_notification(rows[0]) if rows else None


def list_pending_email_rows(
    conn: Executor, source_event_id: str
) -> list[dict[str, Any]]:
    """The source's email-channel rows still ``pending`` (RC-N2 recovery: a
    crashed invocation committed the rows but died before the sends, and on
    redelivery the marker ack or the unique-key skip would otherwise strand
    them at ``pending`` forever). Rows already ``sent``/``failed`` are never
    returned — recovery re-sends only what never reached a terminal state;
    a recovered send that exhausts goes ``failed`` (the audited operations
    resend then owns recovery — never retried forever)."""
    sql = select_from(
        _NOTIFICATION_SELECT_COLUMNS,
        "notification",
        where=(
            "source_event_id = %s",
            "channel = 'email'",
            "delivery_state = 'pending'",
        ),
    )
    return [
        row_to_notification(row)
        for row in _rows_of(conn.execute(sql, (source_event_id,)))
    ]


def insert_notification(conn: Executor, row: dict[str, Any]) -> str | None:
    """Insert one notification row; return its id, or ``None`` when the
    authoritative dedup unique key
    ``(source_event_id, recipient_user_id, channel)`` already holds a row
    (UniqueViolation → **skip-row**: the transaction continues, never a
    retry — D2 layer 2).

    The id is generated here (not left to the column default) because the
    outbox announcement's ``subject`` and ``aggregate_id`` are the
    notification id — one id, written in the same transaction.
    """
    notification_id = str(uuid.uuid4())
    sql = insert_into("notification", ("id", *_NOTIFICATION_COLUMNS))
    params = (notification_id, *(row.get(column) for column in _NOTIFICATION_COLUMNS))
    try:
        conn.execute(sql, params)
    except psycopg.errors.UniqueViolation:
        return None
    return notification_id


def mark_read(conn: Executor, notification_id: str, recipient_user_id: str) -> bool:
    """The idempotent-by-state read transition: ``unread → read`` in ONE
    statement carrying the recipient in the WHERE clause (V-2). Returns True
    when this call performed the transition (the caller writes the
    ``NotificationStateChangeEvent`` outbox row in the same transaction);
    False when the row is already ``read`` (publishes nothing) or does not
    exist for this recipient (→ 404)."""
    sql = update_from(
        "notification",
        set_fragments=("state = 'read'", "read_at = now()", "updated_at = now()"),
        where=(
            "id = %s",
            "recipient_user_id = %s",
            "channel = 'in-app'",
            "state = 'unread'",
        ),
    )
    result = conn.execute(sql, (notification_id, recipient_user_id))
    return _rowcount_of(result) == 1


def insert_unresolved(conn: Executor, record: dict[str, Any]) -> None:
    """Record one specifier-resolution gap (ops-visible diagnosis)."""
    sql = insert_into(
        "notification_unresolved_resolution",
        (
            "rule_id",
            "rule_name",
            "category",
            "source_ref",
            "specifier_kind",
            "specifier_value",
            "detail",
        ),
    )
    conn.execute(
        sql,
        (
            record["rule_id"],
            record.get("rule_name"),
            record["category"],
            record["source_ref"],
            record["specifier_kind"],
            record.get("specifier_value"),
            record.get("detail"),
        ),
    )


# --------------------------------------------------------------------------
# Deliveries (the email-channel rows + attempt history)
# --------------------------------------------------------------------------


def get_delivery(conn: Executor, delivery_id: str) -> dict[str, Any] | None:
    """The email-channel delivery record by id, or None."""
    sql = select_from(
        _NOTIFICATION_SELECT_COLUMNS,
        "notification",
        where=("id = %s", "channel = 'email'"),
    )
    rows = _rows_of(conn.execute(sql, (delivery_id,)))
    return row_to_notification(rows[0]) if rows else None


def list_deliveries(
    conn: Executor,
    *,
    state: str | None = None,
    recipient_user_id: str | None = None,
    order_id: str | None = None,
    offset: int = 0,
    limit: int = 50,
) -> tuple[list[dict[str, Any]], int]:
    """One page of email delivery records + the total (ops filters bound)."""
    where: list[str] = ["channel = 'email'"]
    params: list[Any] = []
    if state is not None:
        where.append("delivery_state = %s")
        params.append(state)
    if recipient_user_id is not None:
        where.append("recipient_user_id = %s")
        params.append(recipient_user_id)
    if order_id is not None:
        where.append("order_id = %s")
        params.append(order_id)
    where_clause = where
    total = int(
        _rows_of(
            conn.execute(count_from("notification", where=where_clause), tuple(params))
        )[0][0]
    )
    sql = select_from(
        _NOTIFICATION_SELECT_COLUMNS,
        "notification",
        where=where_clause,
        order_by=("created_at DESC",),
        limit_offset=True,
    )
    rows = _rows_of(conn.execute(sql, (*params, limit, offset)))
    return [row_to_notification(row) for row in rows], total


def insert_delivery_attempt(
    conn: Executor,
    delivery_id: str,
    attempt_no: int,
    kind: str,
    status: str,
    *,
    error_reason: str | None = None,
    operator_user_id: str | None = None,
) -> None:
    """Append one send attempt (``kind`` auto|resend; a resend row REQUIRES
    the operator — the DB CHECK enforces the audit)."""
    sql = insert_into(
        "notification_delivery_attempt",
        (
            "delivery_id",
            "attempt_no",
            "kind",
            "status",
            "error_reason",
            "operator_user_id",
        ),
    )
    conn.execute(
        sql, (delivery_id, attempt_no, kind, status, error_reason, operator_user_id)
    )


def _attempt_row(row: Sequence[Any]) -> dict[str, Any]:
    """Map a ``notification_delivery_attempt`` select row to its dict shape."""
    return {
        "id": str(row[0]),
        "delivery_id": str(row[1]),
        "attempt_no": int(row[2]),
        "kind": str(row[3]),
        "status": str(row[4]),
        "error_reason": row[5],
        "operator_user_id": row[6],
        "created_at": row[7],
    }


#: The attempt table's select column order (the row-mapper shape).
_ATTEMPT_SELECT_COLUMNS = (
    "id",
    "delivery_id",
    "attempt_no",
    "kind",
    "status",
    "error_reason",
    "operator_user_id",
    "created_at",
)


def list_attempts(conn: Executor, delivery_id: str) -> list[dict[str, Any]]:
    """The attempt history of one delivery, oldest first."""
    sql = select_from(
        _ATTEMPT_SELECT_COLUMNS,
        "notification_delivery_attempt",
        where=("delivery_id = %s",),
        order_by=("created_at ASC",),
    )
    return [_attempt_row(row) for row in _rows_of(conn.execute(sql, (delivery_id,)))]


def list_attempts_for_deliveries(
    conn: Executor, delivery_ids: Sequence[str]
) -> dict[str, list[dict[str, Any]]]:
    """The attempt history of a **page** of deliveries in ONE query (RC-N4 —
    no per-row point queries on the ops worklist): ``WHERE delivery_id IN
    (%s, …)`` — one bound placeholder per id (the placeholder shape is
    generated from the count, exactly like :func:`insert_into`'s VALUES;
    every value stays a bound parameter) — grouped per delivery in Python,
    oldest first within each delivery."""
    if not delivery_ids:
        return {}
    placeholders = ", ".join(["%s"] * len(delivery_ids))
    sql = select_from(
        _ATTEMPT_SELECT_COLUMNS,
        "notification_delivery_attempt",
        where=(f"delivery_id IN ({placeholders})",),
        order_by=("created_at ASC",),
    )
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in _rows_of(conn.execute(sql, tuple(delivery_ids))):
        attempt = _attempt_row(row)
        grouped.setdefault(attempt["delivery_id"], []).append(attempt)
    return grouped


def update_delivery_outcome(
    conn: Executor,
    delivery_id: str,
    state: str,
    *,
    last_error: str | None,
) -> bool:
    """Record a delivery outcome: the email row's ``delivery_state`` /
    ``delivery_last_error`` / ``delivery_updated_at`` AND the in-app
    sibling's **full** outcome mirror (``delivery_state`` +
    ``delivery_last_error`` + ``delivery_updated_at``), in one small
    transaction. The mirror is what the contract's ``emailDelivery`` summary
    reads (design › Data model — the in-app row carries the outcome inline),
    so the read surface never queries the sibling. Returns True when the
    state actually transitioned (the caller writes the
    ``NotificationStateChangeEvent`` outbox row in the same transaction)."""
    current = get_delivery(conn, delivery_id)
    if current is None:
        return False
    transitioned = current["delivery_state"] != state
    sql = update_from(
        "notification",
        set_fragments=(
            "delivery_state = %s",
            "delivery_last_error = %s",
            "delivery_updated_at = now()",
            "updated_at = now()",
        ),
        where=("id = %s",),
    )
    conn.execute(sql, (state, last_error, delivery_id))
    if current["source_event_id"] is not None:
        sibling_sql = update_from(
            "notification",
            set_fragments=(
                "delivery_state = %s",
                "delivery_last_error = %s",
                "delivery_updated_at = now()",
                "updated_at = now()",
            ),
            where=(
                "source_event_id = %s",
                "recipient_user_id = %s",
                "channel = 'in-app'",
            ),
        )
        conn.execute(
            sibling_sql,
            (
                state,
                last_error,
                current["source_event_id"],
                current["recipient_user_id"],
            ),
        )
    return bool(transitioned)


# --------------------------------------------------------------------------
# Deadline-sweep checkpoints (ADR-0027)
# --------------------------------------------------------------------------


def checkpoint_exists(
    conn: Executor, task_id: str, category: str, due_date: date
) -> bool:
    """The checkpoint point lookup — the once-per-due-date guarantee."""
    sql = count_from(
        "deadline_sweep_checkpoint",
        where=("task_id = %s", "category = %s", "due_date = %s"),
    )
    rows = _rows_of(conn.execute(sql, (task_id, category, due_date)))
    return bool(rows) and int(rows[0][0]) > 0


def insert_checkpoint(
    conn: Executor, task_id: str, category: str, due_date: date
) -> bool:
    """Insert the checkpoint row (in the SAME transaction as the task's
    notifications). Returns False when the unique key already holds it (a
    concurrent run — skip, never re-notify)."""
    sql = insert_into("deadline_sweep_checkpoint", ("task_id", "category", "due_date"))
    try:
        conn.execute(sql, (task_id, category, due_date))
    except psycopg.errors.UniqueViolation:
        return False
    return True


def retire_checkpoints(conn: Executor, task_id: str) -> int:
    """The closed-task freshness leg: retire the task's checkpoints (the
    ONLY retirement mechanism — TM-3: never by age). Returns the count."""
    sql = "DELETE FROM deadline_sweep_checkpoint WHERE task_id = %s"
    result = conn.execute(sql, (task_id,))
    return _rowcount_of(result)


# --------------------------------------------------------------------------
# Unresolved resolutions (ops list)
# --------------------------------------------------------------------------


def list_unresolved(
    conn: Executor,
    *,
    rule_id: str | None = None,
    category: str | None = None,
    offset: int = 0,
    limit: int = 50,
) -> tuple[list[dict[str, Any]], int]:
    """One page of unresolved-resolution records, newest first + total."""
    where: list[str] = []
    params: list[Any] = []
    if rule_id is not None:
        where.append("rule_id = %s")
        params.append(rule_id)
    if category is not None:
        where.append("category = %s")
        params.append(category)
    where_clause = where or None
    total = int(
        _rows_of(
            conn.execute(
                count_from("notification_unresolved_resolution", where=where_clause),
                tuple(params),
            )
        )[0][0]
    )
    sql = select_from(
        _UNRESOLVED_SELECT_COLUMNS,
        "notification_unresolved_resolution",
        where=where_clause,
        order_by=("created_at DESC",),
        limit_offset=True,
    )
    rows = _rows_of(conn.execute(sql, (*params, limit, offset)))
    return [row_to_unresolved(row) for row in rows], total


# --------------------------------------------------------------------------
# Retention (bounded DELETE loops — TM-3: checkpoints are EXEMPT)
# --------------------------------------------------------------------------

#: The age-retained tables (design › Data model — ``deadline_sweep_checkpoint``
#: is deliberately absent: retired solely by the closed-task freshness leg).
RETENTION_TABLES: tuple[str, ...] = (
    "notification_delivery_attempt",
    "notification",
    "notification_unresolved_resolution",
)


def delete_older_than(
    conn: Executor, table: str, cutoff: datetime, limit: int = 1000
) -> int:
    """One bounded retention pass: delete up to ``limit`` rows older than
    ``cutoff``. Parameterized; ``DELETE``, never ``TRUNCATE`` (DSQL has no
    TRUNCATE). The attempts table is deleted first (the FK to ``notification``
    — attempts are created within seconds of their notification, so the same
    cutoff empties both). Returns the deleted count (0 terminates the loop).

    The table name is an identifier (it cannot be parameterized): it is
    validated fail-closed through :func:`~galaxy_common.db.safe_identifier`
    AND whitelisted against :data:`RETENTION_TABLES` before any SQL text
    exists — ``deadline_sweep_checkpoint`` is deliberately NOT in the set
    (TM-3: checkpoints are exempt from age-based deletion entirely). The
    cutoff and limit are bound parameters.
    """
    safe_identifier(table)
    if table not in RETENTION_TABLES:
        raise ValueError("table is not in the retention set")
    inner = select_from(("id",), table, where=("created_at < %s",)) + " LIMIT %s"
    sql = delete_from(table, where=("created_at < %s", f"id IN ({inner})"))
    result = conn.execute(sql, (cutoff, cutoff, limit))
    return _rowcount_of(result)


# --------------------------------------------------------------------------
# Outbox recovery (design › Workflows 5 — board m-2028)
# --------------------------------------------------------------------------

#: The per-run eligibility batch (design › Workflows 5 — ``LIMIT 100``; the
#: value is a bound parameter, the shape rides the validated composer).
OUTBOX_ELIGIBLE_LIMIT = 100

#: The eligibility statement (module constant — the table name comes from
#: :data:`notifications.events.OUTBOX_TABLE`, validated by
#: :func:`~galaxy_common.db.select_from`; the cutoff and the limit are bound
#: parameters). Same bounded-delay shape as the shared sweeper: unpublished
#: rows older than the cutoff, oldest first.
_OUTBOX_ELIGIBLE_SQL = select_from(
    ("id", "payload"),
    OUTBOX_TABLE,
    where=("published_at IS NULL", "created_at < %s"),
    order_by=("created_at ASC",),
    limit_offset=True,
)


def select_unpublished_outbox(
    conn: Executor, cutoff: datetime
) -> list[tuple[str, Any]]:
    """One outbox-recovery eligibility pass: up to
    :data:`OUTBOX_ELIGIBLE_LIMIT` rows with ``published_at IS NULL`` and
    ``created_at < cutoff``, oldest first — ``(id, envelope)`` pairs (the
    stored envelope JSON deserializes to a dict through the jsonb column)."""
    rows = _rows_of(
        conn.execute(_OUTBOX_ELIGIBLE_SQL, (cutoff, OUTBOX_ELIGIBLE_LIMIT, 0))
    )
    return [(str(row[0]), row[1]) for row in rows]


def count_marked_outbox(conn: Executor, ids: Sequence[str]) -> int:
    """How many of the swept outbox ids now carry ``published_at`` (the run
    metric's republished count — the shared tail marks each row in its own
    transaction after a successful publish). One bound placeholder per id
    (the RC-N4 placeholder shape); every value stays a bound parameter."""
    if not ids:
        return 0
    placeholders = ", ".join(["%s"] * len(ids))
    sql = count_from(
        OUTBOX_TABLE,
        where=(f"id IN ({placeholders})", "published_at IS NOT NULL"),
    )
    rows = _rows_of(conn.execute(sql, tuple(ids)))
    return int(rows[0][0]) if rows else 0
