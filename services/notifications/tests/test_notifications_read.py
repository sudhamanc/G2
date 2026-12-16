"""Read-side tests (task 4.2): the spec scenarios "User lists own unread
notifications", "Mark-as-read is idempotent", "Reading another user's
notification is forbidden" and "Read state change is announced" — plus the
owner-scoping pins (V-1/V-2) and the paging/fields conventions."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fakedb import FakeDSQL
from galaxy_common.testing import make_api_event
from testkit import PM

from notifications import notifications
from notifications.config import BASE_PATH

LIST_PATH = f"{BASE_PATH}/notification"
UNREAD_PATH = f"{BASE_PATH}/notification/unreadCount"


def _seed_notification(
    fake_db: FakeDSQL,
    *,
    recipient: str = "pm-1",
    source: str = "ev-1",
    channel: str = "in-app",
    state: str = "unread",
    age_seconds: int = 0,
    delivery_state: str | None = None,
    delivery_last_error: str | None = None,
    delivery_updated_at: datetime | None = None,
) -> str:
    notification_id = str(uuid.uuid4())
    base = datetime.now(UTC) - timedelta(seconds=age_seconds)
    fake_db.tables.setdefault("notification", []).append(
        {
            "id": notification_id,
            "recipient_user_id": recipient,
            "channel": channel,
            "category": "jeopardy",
            "severity": "warning",
            "title": f"Jeopardy on order po-1 ({source})",
            "body": "A plan item of order po-1 is in jeopardy.",
            "rule_id": str(uuid.uuid4()),
            "rule_name": "jeopardy-project-pm",
            "order_id": "po-1",
            "project_id": None,
            "task_id": None,
            "task_title": None,
            "task_due_date": None,
            "source_event_id": source,
            "correlation_id": "corr-abc-123",
            "recipient_email": "pm-1@example.internal" if channel == "email" else None,
            "state": state,
            "delivery_state": delivery_state,
            "delivery_last_error": delivery_last_error,
            "delivery_updated_at": delivery_updated_at,
            "created_at": base,
            "read_at": base if state == "read" else None,
            "updated_at": base,
        }
    )
    return notification_id


def _get(event: dict[str, Any]) -> dict[str, Any]:
    response = notifications.list_notification_handler(event, None)
    return response


def test_user_lists_own_unread_notifications(fake_db: FakeDSQL, as_caller: Any) -> None:
    """The spec scenario: exactly the unread rows + the paging headers +
    count 2."""
    as_caller(PM)
    _seed_notification(fake_db, recipient="pm-1", source="ev-1", age_seconds=10)
    _seed_notification(fake_db, recipient="pm-1", source="ev-2", age_seconds=5)
    _seed_notification(
        fake_db, recipient="pm-1", source="ev-3", state="read", age_seconds=1
    )
    _seed_notification(fake_db, recipient="pm-2", source="ev-4", age_seconds=1)

    response = _get(
        make_api_event(method="GET", path=LIST_PATH, query_string="unread=true")
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert len(body) == 2  # exactly the unread rows
    assert all(item["state"] == "unread" for item in body)
    assert all(item["recipientUserId"] == "pm-1" for item in body)
    # Newest first.
    assert body[0]["sourceEventId"] == "ev-2"
    assert response["headers"]["x-total-count"] == "2"
    assert response["headers"]["x-result-count"] == "2"


def test_list_has_no_recipient_parameter(fake_db: FakeDSQL, as_caller: Any) -> None:
    """V-1/R9: a filter naming another user can only ever return the
    caller's rows — there is no recipient parameter at all."""
    as_caller(PM)
    _seed_notification(fake_db, recipient="pm-1", source="ev-1")
    _seed_notification(fake_db, recipient="pm-2", source="ev-2")
    response = _get(
        make_api_event(
            method="GET",
            path=LIST_PATH,
            query_string="recipientUserId=pm-2&userId=pm-2",
        )
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert all(item["recipientUserId"] == "pm-1" for item in body)
    assert len(body) == 1


def test_unread_count(fake_db: FakeDSQL, as_caller: Any) -> None:
    as_caller(PM)
    _seed_notification(fake_db, recipient="pm-1", source="ev-1")
    _seed_notification(fake_db, recipient="pm-1", source="ev-2")
    _seed_notification(fake_db, recipient="pm-1", source="ev-3", state="read")
    _seed_notification(fake_db, recipient="pm-2", source="ev-4")
    response = notifications.unread_count_handler(
        make_api_event(method="GET", path=UNREAD_PATH), None
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body == {"@type": "NotificationUnreadCount", "unreadCount": 2}


def test_reading_another_users_notification_is_forbidden(
    fake_db: FakeDSQL, as_caller: Any
) -> None:
    """The spec scenario: a foreign id is a 404 carrying no content of the
    foreign row — indistinguishable from missing."""
    as_caller(PM)
    foreign_id = _seed_notification(fake_db, recipient="pm-2", source="ev-foreign")
    missing_id = str(uuid.uuid4())

    foreign = notifications.get_notification_handler(
        make_api_event(method="GET", path=f"{LIST_PATH}/{foreign_id}"), None
    )
    missing = notifications.get_notification_handler(
        make_api_event(method="GET", path=f"{LIST_PATH}/{missing_id}"), None
    )
    assert foreign["statusCode"] == 404
    assert missing["statusCode"] == 404
    # Indistinguishable: identical bodies, no content of the foreign row.
    assert foreign["body"] == missing["body"]
    assert "Jeopardy" not in foreign["body"]


def test_mark_as_read_is_idempotent(fake_db: FakeDSQL, as_caller: Any) -> None:
    """The spec scenario: the second call is not an error, the state does
    not change and the unread count decreases by exactly one across both
    calls."""
    as_caller(PM)
    _seed_notification(fake_db, recipient="pm-1", source="ev-1")
    _seed_notification(fake_db, recipient="pm-1", source="ev-2")
    notification_id = fake_db.tables["notification"][0]["id"]

    first = notifications.mark_notification_read_handler(
        make_api_event(method="POST", path=f"{LIST_PATH}/{notification_id}/read"), None
    )
    assert first["statusCode"] == 200
    assert json.loads(first["body"])["state"] == "read"

    count_after_first = json.loads(
        notifications.unread_count_handler(
            make_api_event(method="GET", path=UNREAD_PATH), None
        )["body"]
    )["unreadCount"]
    assert count_after_first == 1  # decreased by exactly one

    second = notifications.mark_notification_read_handler(
        make_api_event(method="POST", path=f"{LIST_PATH}/{notification_id}/read"), None
    )
    assert second["statusCode"] == 200  # not an error
    assert json.loads(second["body"])["state"] == "read"

    count_after_second = json.loads(
        notifications.unread_count_handler(
            make_api_event(method="GET", path=UNREAD_PATH), None
        )["body"]
    )["unreadCount"]
    assert count_after_second == 1  # unchanged by the second call


def test_read_state_change_is_announced(fake_db: FakeDSQL, as_caller: Any) -> None:
    """The spec scenario: exactly one state-change outbox row on the
    transition; the re-mark publishes nothing."""
    as_caller(PM)
    _seed_notification(fake_db, recipient="pm-1", source="ev-1")
    notification_id = fake_db.tables["notification"][0]["id"]

    notifications.mark_notification_read_handler(
        make_api_event(method="POST", path=f"{LIST_PATH}/{notification_id}/read"), None
    )
    outbox = fake_db.tables.get("notification_outbox", [])
    assert len(outbox) == 1
    payload = outbox[0]["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    assert payload["type"] == "galaxy.notifications.NotificationStateChangeEvent"
    assert payload["data"]["event"]["notification"]["state"] == "read"
    assert outbox[0]["aggregate_id"] == notification_id

    # The re-mark publishes nothing.
    notifications.mark_notification_read_handler(
        make_api_event(method="POST", path=f"{LIST_PATH}/{notification_id}/read"), None
    )
    assert len(fake_db.tables.get("notification_outbox", [])) == 1


def test_mark_read_foreign_id_is_a_404_and_marks_nothing(
    fake_db: FakeDSQL, as_caller: Any
) -> None:
    as_caller(PM)
    foreign_id = _seed_notification(fake_db, recipient="pm-2", source="ev-foreign")
    response = notifications.mark_notification_read_handler(
        make_api_event(method="POST", path=f"{LIST_PATH}/{foreign_id}/read"), None
    )
    assert response["statusCode"] == 404
    # The foreign row is untouched.
    assert fake_db.tables["notification"][0]["state"] == "unread"


def test_email_delivery_summary_rides_the_in_app_row(
    fake_db: FakeDSQL, as_caller: Any
) -> None:
    """The in-app row carries the email delivery outcome **inline** (the
    outcome transaction mirrors the sibling email row's full outcome to it —
    design › Data model): the summary reads the in-app row's own mirror, not
    the sibling. The seeded sibling carries a DIFFERENT (stale) state to pin
    that the summary never reads it."""
    as_caller(PM)
    updated = datetime.now(UTC)
    _seed_notification(
        fake_db,
        recipient="pm-1",
        source="ev-1",
        delivery_state="failed",
        delivery_last_error="boom",
        delivery_updated_at=updated,
    )
    _seed_notification(
        fake_db,
        recipient="pm-1",
        source="ev-1",
        channel="email",
        delivery_state="pending",  # stale — never read by the summary
    )
    response = _get(make_api_event(method="GET", path=LIST_PATH))
    body = json.loads(response["body"])
    assert len(body) == 1  # only the in-app row is listed
    summary = body[0]["emailDelivery"]
    assert summary is not None
    assert summary["state"] == "failed"  # the in-app row's own mirror
    assert summary["lastError"] == "boom"
    assert summary["updatedAt"] == updated.isoformat()


def test_list_page_issues_exactly_one_notification_query_plus_count(
    fake_db: FakeDSQL, as_caller: Any
) -> None:
    """RC-N1 regression pin: a list page issues exactly the page query + the
    count — never a per-row sibling transaction (the old N+1: up to 1001
    DSQL transactions per request at limit=1000 on the bell's hot path)."""
    as_caller(PM)
    for index in range(5):
        _seed_notification(fake_db, recipient="pm-1", source=f"ev-{index}")
        _seed_notification(
            fake_db,
            recipient="pm-1",
            source=f"ev-{index}",
            channel="email",
            delivery_state="sent",
        )
    response = _get(
        make_api_event(method="GET", path=LIST_PATH, query_string="limit=1000")
    )
    assert response["statusCode"] == 200
    assert len(json.loads(response["body"])) == 5
    notification_queries = [
        entry for entry in fake_db.executed if "FROM notification" in entry[0]
    ]
    # Exactly the COUNT(*) + the page SELECT — no sibling lookups.
    assert len(notification_queries) == 2
    assert not any("channel = 'email'" in sql for sql, _ in notification_queries)


def test_fields_selection_and_unknown_attribute(
    fake_db: FakeDSQL, as_caller: Any
) -> None:
    as_caller(PM)
    _seed_notification(fake_db, recipient="pm-1", source="ev-1")
    response = _get(
        make_api_event(method="GET", path=LIST_PATH, query_string="fields=title,state")
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    item = body[0]
    assert "title" in item and "state" in item
    # Identity + required attributes are always kept.
    assert "id" in item and "@type" in item

    bad = _get(
        make_api_event(method="GET", path=LIST_PATH, query_string="fields=bogus")
    )
    assert bad["statusCode"] == 400
    error = json.loads(bad["body"])
    assert error["reason"] == "InvalidFieldSelection"


def test_paging_bounds(fake_db: FakeDSQL, as_caller: Any) -> None:
    as_caller(PM)
    _seed_notification(fake_db, recipient="pm-1", source="ev-1")
    too_big = _get(
        make_api_event(method="GET", path=LIST_PATH, query_string="limit=1001")
    )
    assert too_big["statusCode"] == 400
    negative = _get(
        make_api_event(method="GET", path=LIST_PATH, query_string="offset=-1")
    )
    assert negative["statusCode"] == 400
    page = _get(
        make_api_event(method="GET", path=LIST_PATH, query_string="offset=0&limit=1")
    )
    assert page["statusCode"] == 200


def test_category_and_order_filters(fake_db: FakeDSQL, as_caller: Any) -> None:
    as_caller(PM)
    _seed_notification(fake_db, recipient="pm-1", source="ev-1")
    by_category = _get(
        make_api_event(method="GET", path=LIST_PATH, query_string="category=jeopardy")
    )
    assert by_category["statusCode"] == 200
    assert len(json.loads(by_category["body"])) == 1
    bad_category = _get(
        make_api_event(method="GET", path=LIST_PATH, query_string="category=nope")
    )
    assert bad_category["statusCode"] == 400
    by_order = _get(
        make_api_event(method="GET", path=LIST_PATH, query_string="orderId=po-1")
    )
    assert len(json.loads(by_order["body"])) == 1
