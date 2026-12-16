"""Events tests (task 5.4 — design › Events; threat-model I-4): the envelope
per event type, the same-transaction outbox write, the absence of any email
field in payloads (structural), and the correlation id carried event →
notification row → announcement."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from fakedb import FakeDSQL
from galaxy_common.db import transaction
from galaxy_common.events import build_envelope

from notifications import events, repository


def _row(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "e1a2c3d4-0000-4000-8000-000000000006",
        "recipient_user_id": "pm-1",
        "channel": "in-app",
        "category": "jeopardy",
        "severity": "warning",
        "title": "Jeopardy on order po-1",
        "body": "A plan item of order po-1 is in jeopardy.",
        "rule_id": "a1b2c3d4-0000-4000-8000-000000000001",
        "rule_name": "jeopardy-project-pm",
        "order_id": "po-1",
        "project_id": "b1c2d3e4-0000-4000-8000-000000000001",
        "task_id": None,
        "task_title": None,
        "task_due_date": None,
        "source_event_id": "3f7a9c2e-1b4d-4e8a-9c2f-5d6e7f8a9b0c",
        "correlation_id": "corr-abc-123",
        "recipient_email": "pm-1@example.internal",
        "state": "unread",
        "delivery_state": None,
        "delivery_last_error": None,
        "delivery_updated_at": None,
        "created_at": datetime(2026, 12, 14, 10, 0, 2, tzinfo=UTC),
        "read_at": None,
        "updated_at": datetime(2026, 12, 14, 10, 0, 2, tzinfo=UTC),
    }
    base.update(overrides)
    return base


def test_create_event_envelope_shape() -> None:
    """The platform envelope: type = galaxy.notifications.NotificationCreateEvent,
    source = urn:galaxy:notifications, subject = the notification id,
    correlationid extension populated; **orderid omitted** (orderId travels
    in data.event)."""
    spec = events.create_event_spec(_row())
    envelope = build_envelope(spec, correlation_id="corr-abc-123")
    assert envelope["type"] == "galaxy.notifications.NotificationCreateEvent"
    assert envelope["source"] == "urn:galaxy:notifications"
    assert envelope["subject"] == "e1a2c3d4-0000-4000-8000-000000000006"
    assert envelope["correlationid"] == "corr-abc-123"
    assert "orderid" not in envelope  # the asyncapi omits it (L1)
    assert envelope["id"] == envelope["data"]["eventId"]
    notification = envelope["data"]["event"]["notification"]
    assert notification["id"] == "e1a2c3d4-0000-4000-8000-000000000006"
    assert notification["orderId"] == "po-1"  # in data.event, not the extension
    assert notification["channel"] == "in-app"


def test_state_change_envelope_changed_fields_only() -> None:
    """The state-change event carries the id + the changed fields only (TMF
    convention)."""
    read_spec = events.state_change_event_spec(
        "n-6", {"state": "read", "readDate": "2026-12-14T10:05:00+00:00"}
    )
    envelope = build_envelope(read_spec, correlation_id="corr-req-789")
    assert envelope["type"] == "galaxy.notifications.NotificationStateChangeEvent"
    notification = envelope["data"]["event"]["notification"]
    assert notification == {
        "id": "n-6",
        "state": "read",
        "readDate": "2026-12-14T10:05:00+00:00",
    }
    delivery_spec = events.state_change_event_spec(
        "n-5", {"deliveryState": "failed", "lastError": "boom"}
    )
    envelope2 = build_envelope(delivery_spec, correlation_id="corr-def-456")
    assert envelope2["data"]["event"]["notification"] == {
        "id": "n-5",
        "deliveryState": "failed",
        "lastError": "boom",
    }


def test_announced_payload_has_no_email_field() -> None:
    """Structural PII guarantee (I-4): the announced payload is built
    field-by-field and the AnnouncedNotification schema has NO email field —
    no recipient email address can ever ride an announcement, whatever the
    row carries."""
    announced = events.announced_notification(_row())
    assert "recipient_email" not in announced
    serialized = json.dumps(announced).lower()
    assert "email" not in serialized
    assert "pm-1@example.internal" not in json.dumps(announced)
    # The full field set matches the contract's AnnouncedNotification.
    assert set(announced) == {
        "id",
        "category",
        "severity",
        "title",
        "body",
        "ruleId",
        "orderId",
        "projectId",
        "taskRef",
        "sourceEventId",
        "correlationId",
        "recipientUserId",
        "channel",
        "state",
        "createdDate",
    }


def test_outbox_row_written_in_the_same_transaction(fake_db: FakeDSQL, tx) -> None:
    """The outbox row is written inside the caller's transaction (same
    connection — the row and the notification commit atomically); a rolled-
    back transaction publishes nothing."""

    def work(conn: Any) -> str:
        notification_id = repository.insert_notification(conn, _row())
        assert notification_id is not None
        row = dict(_row())
        row["id"] = notification_id
        events.write_create_event(conn, row, correlation_id="corr-abc-123")
        return notification_id

    notification_id = tx(work)
    outbox_rows = fake_db.tables["notification_outbox"]
    assert len(outbox_rows) == 1
    payload = outbox_rows[0]["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    assert payload["data"]["event"]["notification"]["id"] == notification_id
    assert outbox_rows[0]["aggregate_id"] == notification_id
    assert outbox_rows[0]["event_type"] == "NotificationCreateEvent"

    # A rolled-back transaction leaves no outbox row.
    def failing(conn: Any) -> None:
        repository.insert_notification(conn, _row(source_event_id="ev-2"))
        events.write_create_event(
            conn, _row(source_event_id="ev-2"), correlation_id="c"
        )
        raise RuntimeError("boom")

    try:
        transaction(failing)
    except RuntimeError:
        pass
    assert len(fake_db.tables["notification_outbox"]) == 1  # unchanged


def test_correlation_id_carried_end_to_end(fake_db: FakeDSQL, tx) -> None:
    """Q10: one correlation id — event → notification row → announcement."""

    def work(conn: Any) -> None:
        row = _row()
        notification_id = repository.insert_notification(conn, row)
        assert notification_id is not None
        row["id"] = notification_id
        events.write_create_event(conn, row, correlation_id="corr-abc-123")

    tx(work)
    stored = fake_db.tables["notification"][0]
    assert stored["correlation_id"] == "corr-abc-123"
    payload = fake_db.tables["notification_outbox"][0]["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    assert payload["correlationid"] == "corr-abc-123"
    assert payload["data"]["correlationId"] == "corr-abc-123"
    assert payload["data"]["event"]["notification"]["correlationId"] == "corr-abc-123"


def test_outbox_table_name() -> None:
    assert events.OUTBOX_TABLE == "notification_outbox"
    assert events.COMPONENT == "notifications"
