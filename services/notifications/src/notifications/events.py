"""Event construction and the transactional outbox for the notifications
component (design › Events; contract › asyncapi/notifications.yaml).

Two announced event types, both in the platform envelope
(``type = galaxy.notifications.<EventType>``, ``source = urn:galaxy:notifications``,
extension ``correlationid`` populated; **``orderid`` omitted** per the
asyncapi — the hub-boundary rule, orderId travels in ``data.event``):

- ``NotificationCreateEvent`` — subject = the notification id, exactly one
  per created in-app notification row (the ``AnnouncedNotification`` schema
  has ``channel`` const ``in-app`` — an ``email``-only rule produces delivery
  records, not announcements);
- ``NotificationStateChangeEvent`` — the notification id plus the **changed
  fields only** (TMF convention): ``state``/``readDate`` for a read
  transition, ``deliveryState``/``lastError`` for a delivery-outcome
  transition.

**Structural PII guarantee:** the announced payload is built field-by-field
from the row — the ``AnnouncedNotification`` schema has **no email field**,
so no recipient email address can ever ride an announcement (threat-model
I-4). :func:`announced_notification` is the single construction point and
its output is pinned by a test asserting no email-shaped key exists.

Outbox rows are written in the **same DSQL transaction** as every
notification insert and state change (:class:`~galaxy_common.events.OutboxWriter`
on ``notification_outbox``); post-commit publish goes through the shared
:class:`~galaxy_common.outbox.OutboxBinding` tail (HubPublisher + the
conditional ``published_at`` mark — the shared sweeper recovers anything
left unpublished).
"""

from __future__ import annotations

from typing import Any

from galaxy_common.db import ConnectionProvider, Executor
from galaxy_common.events import EventSpec, OutboxRow, OutboxWriter
from galaxy_common.outbox import OutboxBinding

__all__ = [
    "COMPONENT",
    "OUTBOX_TABLE",
    "announced_notification",
    "binding",
    "create_event_spec",
    "state_change_event_spec",
    "write_create_event",
    "write_state_change",
]

#: The component (the envelope ``source`` suffix + the type segment).
COMPONENT = "notifications"

#: The registry table name (the event-hub sweeper's ``GALAXY_OUTBOX_TABLES``
#: entry — additive, task 8.2).
OUTBOX_TABLE = "notification_outbox"

_writer = OutboxWriter(OUTBOX_TABLE)


def _isoformat(value: Any) -> str | None:
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def announced_notification(row: dict[str, Any]) -> dict[str, Any]:
    """The created in-app notification row as announced — the fields of the
    contract's ``AnnouncedNotification`` schema, built field-by-field.

    **No email field exists here** (structural — the schema has none): the
    recipient's email address never rides an announcement, whatever the row
    carries.
    """
    task_ref: dict[str, Any] | None = None
    if row.get("task_id") is not None:
        task_ref = {
            "id": row["task_id"],
            "title": row.get("task_title"),
            "dueDate": _isoformat(row.get("task_due_date")),
        }
    return {
        "id": row["id"],
        "category": row["category"],
        "severity": row["severity"],
        "title": row["title"],
        "body": row["body"],
        "ruleId": row["rule_id"],
        "orderId": row.get("order_id"),
        "projectId": row.get("project_id"),
        "taskRef": task_ref,
        "sourceEventId": row["source_event_id"],
        "correlationId": row["correlation_id"],
        "recipientUserId": row["recipient_user_id"],
        "channel": "in-app",
        "state": row["state"],
        "createdDate": _isoformat(row.get("created_at")),
    }


def create_event_spec(row: dict[str, Any]) -> EventSpec:
    """The ``NotificationCreateEvent`` spec for one created in-app row
    (subject = the notification id; ``orderid`` omitted — orderId travels in
    ``data.event.notification.orderId``)."""
    return EventSpec(
        component=COMPONENT,
        event_type="NotificationCreateEvent",
        subject=str(row["id"]),
        event={"notification": announced_notification(row)},
        order_id=None,
    )


def state_change_event_spec(notification_id: str, changed: dict[str, Any]) -> EventSpec:
    """The ``NotificationStateChangeEvent`` spec — the notification id plus
    the changed fields only (``state``/``readDate`` or
    ``deliveryState``/``lastError``; at least one is always present)."""
    payload: dict[str, Any] = {"id": notification_id, **changed}
    return EventSpec(
        component=COMPONENT,
        event_type="NotificationStateChangeEvent",
        subject=notification_id,
        event={"notification": payload},
        order_id=None,
    )


def write_create_event(
    conn: Executor, row: dict[str, Any], *, correlation_id: str
) -> OutboxRow:
    """Write the ``NotificationCreateEvent`` outbox row **inside the caller's
    transaction** (same connection — the row and the notification commit
    atomically)."""
    return _writer.write(conn, create_event_spec(row), correlation_id=correlation_id)


def write_state_change(
    conn: Executor,
    notification_id: str,
    changed: dict[str, Any],
    *,
    correlation_id: str,
) -> OutboxRow:
    """Write the ``NotificationStateChangeEvent`` outbox row inside the
    caller's transaction (the mark-read transition / delivery outcome)."""
    return _writer.write(
        conn,
        state_change_event_spec(notification_id, changed),
        correlation_id=correlation_id,
    )


def binding(provider: ConnectionProvider | None = None) -> OutboxBinding:
    """The shared post-commit publish tail for this component's outbox
    (the publisher factory resolves the ``deps`` seam per call, so tests
    swap it between calls)."""
    from notifications import deps

    return OutboxBinding(
        table=OUTBOX_TABLE,
        publisher=deps.get_publisher,
        provider_default=provider,
    )
