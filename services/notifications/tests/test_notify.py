"""Unit tests for the notify machinery's RC-N2 stranded-pending recovery
(the bounded-send loop itself is pinned through the consumer/sweep tests)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from fakedb import FakeDSQL

from notifications import notify


class _FakeTransport:
    def __init__(self, *, fail: bool = False):
        self.fail = fail
        self.sends: list[dict[str, Any]] = []

    def send(self, **kwargs: Any) -> None:
        if self.fail:
            from notifications.transport import EmailTransportError

            raise EmailTransportError("EmailCaptureTransportError: connection refused")
        self.sends.append(kwargs)


def _seed_pending_email(fake_db: FakeDSQL, *, attempts: int = 0) -> str:
    """One source's email row still ``pending``, optionally with a partial
    attempt history (a crash mid-send-loop)."""
    delivery_id = str(uuid.uuid4())
    fake_db.tables.setdefault("notification", []).append(
        {
            "id": delivery_id,
            "recipient_user_id": "pm-1",
            "channel": "email",
            "category": "jeopardy",
            "severity": "warning",
            "title": "Jeopardy on order po-1",
            "body": "Order po-1: a plan item is in jeopardy.",
            "rule_id": str(uuid.uuid4()),
            "rule_name": "jeopardy-project-pm",
            "order_id": "po-1",
            "project_id": None,
            "task_id": None,
            "task_title": None,
            "task_due_date": None,
            "source_event_id": "ev-1",
            "correlation_id": "corr-abc-123",
            "recipient_email": "pm-1@example.internal",
            "state": "unread",
            "delivery_state": "pending",
            "delivery_last_error": None,
            "delivery_updated_at": None,
            "created_at": datetime.now(UTC),
            "read_at": None,
            "updated_at": datetime.now(UTC),
        }
    )
    for index in range(attempts):
        fake_db.tables.setdefault("notification_delivery_attempt", []).append(
            {
                "id": str(uuid.uuid4()),
                "delivery_id": delivery_id,
                "attempt_no": index + 1,
                "kind": "auto",
                "status": "failed",
                "error_reason": "boom",
                "operator_user_id": None,
                "created_at": datetime.now(UTC),
            }
        )
    return delivery_id


def test_recovery_continues_the_attempt_numbering(
    fake_db: FakeDSQL, provider: Any
) -> None:
    """A recovery send continues the delivery's attempt numbering (a crash
    mid-send-loop left attempt 1 recorded)."""
    _seed_pending_email(fake_db, attempts=1)
    transport = _FakeTransport()
    notify.recover_pending_sends(
        "ev-1", provider=provider, sleep=lambda _s: None, transport=transport
    )
    assert len(transport.sends) == 1
    assert transport.sends[0]["to"] == "pm-1@example.internal"
    attempts = fake_db.tables["notification_delivery_attempt"]
    assert [a["attempt_no"] for a in attempts] == [1, 2]
    assert attempts[1]["status"] == "sent"
    assert attempts[1]["kind"] == "auto"
    assert fake_db.tables["notification"][0]["delivery_state"] == "sent"


def test_recovery_exhaustion_marks_failed_for_the_audited_resend(
    fake_db: FakeDSQL, provider: Any
) -> None:
    """A recovered send that exhausts goes ``failed`` + last error — the
    audited operations resend then owns recovery. A second recovery run finds
    nothing pending (never retried forever)."""
    _seed_pending_email(fake_db, attempts=0)
    transport = _FakeTransport(fail=True)
    notify.recover_pending_sends(
        "ev-1", provider=provider, sleep=lambda _s: None, transport=transport
    )
    assert len(transport.sends) == 0
    email_row = fake_db.tables["notification"][0]
    assert email_row["delivery_state"] == "failed"
    assert email_row["delivery_last_error"]
    assert len(fake_db.tables["notification_delivery_attempt"]) == 3
    # The second run: nothing pending → no send, no further attempt rows.
    notify.recover_pending_sends(
        "ev-1", provider=provider, sleep=lambda _s: None, transport=transport
    )
    assert len(transport.sends) == 0
    assert len(fake_db.tables["notification_delivery_attempt"]) == 3
