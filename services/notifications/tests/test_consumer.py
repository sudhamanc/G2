"""Consumer tests (task 5.1 — design › Workflows 1, the pinned TM-2
ordering): the redelivery/no-duplicate scenarios, the no-match ack, the
propagation-bound path, duplicate resolution, email delivery recording +
bounded-retry exhaustion, the no-email recipient, the TM-7 component-prefix
mismatch, the invalid-envelope permanent ack and the freshness branch."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

from fakedb import FakeDSQL

from notifications import consumer, deps

# --------------------------------------------------------------------------
# Staging helpers
# --------------------------------------------------------------------------


class _FakeDdb:
    """The consumed-events table fake (marker present/absent + write
    tracking)."""

    def __init__(self, *, markers: set[str] | None = None, fail_write: bool = False):
        self.markers: set[str] = markers or set()
        self.fail_write = fail_write
        self.written: list[str] = []

    def Table(self, name: str) -> _FakeDdbTable:
        return _FakeDdbTable(self)


class _FakeDdbTable:
    def __init__(self, owner: _FakeDdb):
        self._owner = owner

    def get_item(self, *, Key: dict[str, Any]) -> dict[str, Any]:
        return (
            {"Item": {"event_id": Key["event_id"]}}
            if Key["event_id"] in self._owner.markers
            else {}
        )

    def put_item(self, *, Item: dict[str, Any], ConditionExpression: str) -> None:
        if self._owner.fail_write:
            from botocore.exceptions import ClientError

            raise ClientError({"Error": {"Code": "InternalServerError"}}, "PutItem")
        self._owner.written.append(str(Item["event_id"]))
        self._owner.markers.add(str(Item["event_id"]))


class _FakeUpstream:
    def __init__(self, routes: dict[str, Any]):
        self.routes = routes

    def get_json(
        self,
        path: str,
        *,
        params: dict[str, str] | None = None,
        correlation_id: str | None = None,
    ) -> Any:
        response = self.routes.get(path, "MISSING")
        if response == "MISSING":
            return None
        if isinstance(response, Exception):
            raise response
        return response

    def get_paged(
        self,
        path: str,
        *,
        params: dict[str, str] | None = None,
        correlation_id: str | None = None,
    ) -> list[dict[str, Any]]:
        response = self.routes.get(path, "MISSING")
        if response == "MISSING":
            return []
        if isinstance(response, Exception):
            raise response
        if params and "customer" in params:
            return [
                i
                for i in response
                if str(i.get("customer", "")) == str(params["customer"])
            ]
        if params and "role" in params:
            return [
                i for i in response if str(i.get("role", "")) == str(params["role"])
            ]
        return response


class _FakeTransport:
    def __init__(self, *, fail: bool = False):
        self.fail = fail
        self.sends: list[dict[str, Any]] = []

    def send(self, **kwargs: Any) -> None:
        if self.fail:
            from notifications.transport import EmailTransportError

            raise EmailTransportError("EmailCaptureTransportError: connection refused")
        self.sends.append(kwargs)


class _FakePublisher:
    def __init__(self) -> None:
        self.envelopes: list[dict[str, Any]] = []

    def publish(self, envelope: dict[str, Any]) -> None:
        self.envelopes.append(envelope)


def _stage(
    fake_db: FakeDSQL,
    *,
    markers: set[str] | None = None,
    fail_marker_write: bool = False,
    transport: _FakeTransport | None = None,
    order_routes: dict[str, Any] | None = None,
    identity_routes: dict[str, Any] | None = None,
) -> tuple[_FakeDdb, _FakePublisher]:
    ddb = _FakeDdb(markers=markers, fail_write=fail_marker_write)
    deps.set_dedupe_client(ddb)
    publisher = _FakePublisher()
    deps.set_publisher(publisher)
    deps.set_transport(transport if transport is not None else _FakeTransport())
    deps.set_appsync(None)  # D7 no-op in unit tests
    deps.set_order_client(_FakeUpstream(order_routes or {}))
    deps.set_identity_client(_FakeUpstream(identity_routes or {}))
    return ddb, publisher


def _jeopardy_rule() -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "name": "jeopardy-project-pm",
        "category": "jeopardy",
        "trigger_kind": "event",
        "event_types": ["PlanJeopardyRaisedEvent"],
        "payload_filter": {},
        "sweep_window_days": None,
        "channels": ["in-app", "email"],
        "recipient_specifiers": [{"kind": "projectPm"}],
        "severity": "warning",
        "in_app_title_template": "Jeopardy on order {{order.id}}",
        "in_app_body_template": "A plan item of order {{order.id}} is in jeopardy ({{event.time}}).",
        "email_subject_template": "Jeopardy on order {{order.id}}",
        "email_body_template": "Order {{order.id}}: a plan item is in jeopardy. Correlation {{correlation.id}}.",
        "enabled": True,
        "created_at": None,
        "updated_at": None,
    }


def _seed_rule(fake_db: FakeDSQL, rule: dict[str, Any]) -> None:

    fake_db.tables.setdefault("notification_rule", []).append(
        {
            "id": rule["id"],
            "name": rule["name"],
            "category": rule["category"],
            "trigger_kind": rule["trigger_kind"],
            "event_types": rule["event_types"],
            "payload_filter": rule["payload_filter"],
            "sweep_window_days": rule["sweep_window_days"],
            "channels": rule["channels"],
            "recipient_specifiers": rule["recipient_specifiers"],
            "severity": rule["severity"],
            "in_app_title_template": rule["in_app_title_template"],
            "in_app_body_template": rule["in_app_body_template"],
            "email_subject_template": rule["email_subject_template"],
            "email_body_template": rule["email_body_template"],
            "enabled": rule["enabled"],
            "created_at": None,
            "updated_at": None,
        }
    )


def _record(
    event_type: str = "galaxy.orchestration.PlanJeopardyRaisedEvent",
    *,
    queue: str = "galaxy-eventhub-notifications-orch",
    event_id: str = "ev-1",
    correlation_id: str = "corr-abc-123",
    order_id: str = "po-1",
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if detail is None:
        detail = {
            "specversion": "1.0",
            "id": event_id,
            "source": f"urn:galaxy:{event_type.split('.')[1]}",
            "type": event_type,
            "subject": "pi-1",
            "datacontenttype": "application/json",
            "correlationid": correlation_id,
            "orderid": order_id,
            "data": {
                "eventId": event_id,
                "eventTime": "2026-12-14T10:00:00Z",
                "eventType": event_type.rsplit(".", 1)[-1],
                "correlationId": correlation_id,
                "event": {"planItem": {"id": "pi-1", "orderId": order_id}},
            },
        }
    return {
        "messageId": str(uuid.uuid4()),
        "receiptHandle": "h",
        "attributes": {"approximateReceiveCount": "1"},
        "body": json.dumps({"detail": detail}),
        "eventSourceARN": f"arn:aws:sqs:us-east-2:123456789012:{queue}",
    }


_PM_ORDER = {
    "id": "po-1",
    "relatedParty": [{"role": "customer", "partyOrPartyRole": {"id": "customer-a"}}],
}
_PM_USER = {
    "id": "pm-1",
    "email": "pm-1@example.internal",
    "status": "active",
    "name": "PM One",
}


def _seed_stranded_rows(fake_db: FakeDSQL, *, delivery_state: str = "pending") -> None:
    """Seed the RC-N2 stranded state: one source's in-app row + email row,
    exactly as a crashed invocation's commit would have left them (the email
    row still ``pending`` — the invocation died before the sends)."""
    base: dict[str, Any] = {
        "recipient_user_id": "pm-1",
        "category": "jeopardy",
        "severity": "warning",
        "rule_id": str(uuid.uuid4()),
        "rule_name": "jeopardy-project-pm",
        "order_id": "po-1",
        "project_id": None,
        "task_id": None,
        "task_title": None,
        "task_due_date": None,
        "source_event_id": "ev-1",
        "correlation_id": "corr-abc-123",
        "state": "unread",
        "delivery_last_error": None,
        "delivery_updated_at": None,
        "created_at": datetime.now(UTC),
        "read_at": None,
        "updated_at": datetime.now(UTC),
    }
    fake_db.tables.setdefault("notification", []).extend(
        [
            dict(
                base,
                id=str(uuid.uuid4()),
                channel="in-app",
                title="Jeopardy on order po-1",
                body="A plan item of order po-1 is in jeopardy.",
                recipient_email=None,
                delivery_state=None,
            ),
            dict(
                base,
                id=str(uuid.uuid4()),
                channel="email",
                title="Jeopardy on order po-1",
                body="Order po-1: a plan item is in jeopardy.",
                recipient_email="pm-1@example.internal",
                delivery_state=delivery_state,
            ),
        ]
    )


def _pm_routes() -> tuple[dict[str, Any], dict[str, Any]]:
    return (
        {"/productOrder/po-1": _PM_ORDER},
        {
            "/customerAssignment": [{"customer": "customer-a", "user": {"id": "pm-1"}}],
            "/user/pm-1": _PM_USER,
        },
    )


# --------------------------------------------------------------------------
# The scenarios
# --------------------------------------------------------------------------


def test_jeopardy_event_produces_a_notification(fake_db: FakeDSQL) -> None:
    """Steps 1–6 + commit are the bound path: the assigned PM has a jeopardy
    notification linking order po-1, with the correlation id carried."""
    order_routes, identity_routes = _pm_routes()
    ddb, publisher = _stage(
        fake_db, order_routes=order_routes, identity_routes=identity_routes
    )
    _seed_rule(fake_db, _jeopardy_rule())
    result = consumer.handler({"Records": [_record()]}, None)
    assert result == {"batchItemFailures": []}
    rows = fake_db.tables["notification"]
    assert len(rows) == 2  # in-app + email
    in_app = next(r for r in rows if r["channel"] == "in-app")
    assert in_app["recipient_user_id"] == "pm-1"
    assert in_app["category"] == "jeopardy"
    assert in_app["order_id"] == "po-1"
    assert in_app["correlation_id"] == "corr-abc-123"
    assert in_app["state"] == "unread"
    assert in_app["title"] == "Jeopardy on order po-1"
    # The marker was written post-commit.
    assert ddb.written == ["ev-1"]
    # The hub announcement left via the outbox tail.
    assert any(
        e["type"] == "galaxy.notifications.NotificationCreateEvent"
        for e in publisher.envelopes
    )


def test_redelivered_event_produces_no_duplicate_notification_marker_present(
    fake_db: FakeDSQL,
) -> None:
    """Marker present → ack, no effect (the fast-path skip)."""
    order_routes, identity_routes = _pm_routes()
    _stage(
        fake_db,
        markers={"ev-1"},
        order_routes=order_routes,
        identity_routes=identity_routes,
    )
    _seed_rule(fake_db, _jeopardy_rule())
    result = consumer.handler({"Records": [_record()]}, None)
    assert result == {"batchItemFailures": []}
    assert fake_db.tables.get("notification", []) == []  # nothing created


def test_crash_before_commit_redelivery_reprocesses_and_unique_key_dedups(
    fake_db: FakeDSQL,
) -> None:
    """TM-2 ordering: a crash before the commit leaves the marker ABSENT —
    the redelivery reprocesses; the DSQL unique key (authoritative layer 2)
    dedups the rows a partial commit left behind."""
    order_routes, identity_routes = _pm_routes()
    _stage(fake_db, order_routes=order_routes, identity_routes=identity_routes)
    _seed_rule(fake_db, _jeopardy_rule())
    # First delivery: commits (marker written).
    consumer.handler({"Records": [_record()]}, None)
    first_count = len(fake_db.tables["notification"])
    assert first_count == 2
    # Simulate the crash window: the marker is absent (a pre-commit crash
    # would leave it absent) but the rows committed — the redelivery
    # reprocesses and the unique key inserts nothing.
    ddb = deps.get_dedupe_client()
    ddb.markers.discard("ev-1")  # type: ignore[attr-defined]
    result = consumer.handler({"Records": [_record()]}, None)
    assert result == {"batchItemFailures": []}
    assert len(fake_db.tables["notification"]) == first_count  # no duplicates


def test_crash_between_commit_and_send_redelivery_recovers_pending_email(
    fake_db: FakeDSQL,
) -> None:
    """RC-N2: an invocation that committed and then died before the sends
    (the crash window between step 6 and step 9) strands the email row at
    ``pending`` — the redelivery (marker present → the ack path) re-sends it
    before acking, so the delivery never sticks at ``pending`` forever."""
    _stage(fake_db, markers={"ev-1"})  # the crashed invocation committed + marked
    transport = _FakeTransport()
    deps.set_transport(transport)
    _seed_stranded_rows(fake_db)  # the email row still pending
    result = consumer.handler({"Records": [_record()]}, None)
    assert result == {"batchItemFailures": []}  # acked
    assert len(transport.sends) == 1  # the stranded send recovered
    assert transport.sends[0]["to"] == "pm-1@example.internal"
    rows = fake_db.tables["notification"]
    email_row = next(r for r in rows if r["channel"] == "email")
    in_app = next(r for r in rows if r["channel"] == "in-app")
    assert email_row["delivery_state"] == "sent"
    assert in_app["delivery_state"] == "sent"  # the sibling mirror
    attempts = fake_db.tables["notification_delivery_attempt"]
    assert len(attempts) == 1
    assert attempts[0]["kind"] == "auto"
    assert attempts[0]["attempt_no"] == 1
    # The transition published its state-change event.
    publisher = deps.get_publisher()
    assert any(
        e["type"] == "galaxy.notifications.NotificationStateChangeEvent"
        for e in publisher.envelopes  # type: ignore[attr-defined]
    )


def test_dedup_skip_reprocess_recovers_stranded_pending_email(
    fake_db: FakeDSQL,
) -> None:
    """RC-N2, the marker-absent leg: the marker write failed before the
    crash, so the redelivery reprocesses — the unique key skips the committed
    rows (``email_row_id`` None, ``send_emails`` skips them); the recovery leg
    re-sends the stranded pending email instead of stranding it forever."""
    order_routes, identity_routes = _pm_routes()
    transport = _FakeTransport()
    _stage(
        fake_db,
        transport=transport,
        order_routes=order_routes,
        identity_routes=identity_routes,
    )
    _seed_rule(fake_db, _jeopardy_rule())
    _seed_stranded_rows(fake_db)  # committed by the crashed invocation
    result = consumer.handler({"Records": [_record()]}, None)
    assert result == {"batchItemFailures": []}
    assert len(fake_db.tables["notification"]) == 2  # no duplicates
    assert len(transport.sends) == 1  # the stranded send recovered
    email_row = next(
        r for r in fake_db.tables["notification"] if r["channel"] == "email"
    )
    assert email_row["delivery_state"] == "sent"


def test_recovery_never_touches_sent_or_failed_rows(fake_db: FakeDSQL) -> None:
    """RC-N2 recovery re-sends ONLY ``pending`` rows — a source whose sends
    already reached a terminal state is a no-op (never retried forever)."""
    _stage(fake_db, markers={"ev-1"})
    transport = _FakeTransport()
    deps.set_transport(transport)
    _seed_stranded_rows(fake_db, delivery_state="sent")
    result = consumer.handler({"Records": [_record()]}, None)
    assert result == {"batchItemFailures": []}
    assert transport.sends == []  # nothing re-sent
    assert fake_db.tables.get("notification_delivery_attempt", []) == []


def test_marker_write_failure_never_fails_the_message(fake_db: FakeDSQL) -> None:
    """TM-2: the post-commit marker write is best-effort — a write failure
    is logged + metric'd and never fails the message."""
    order_routes, identity_routes = _pm_routes()
    _stage(
        fake_db,
        fail_marker_write=True,
        order_routes=order_routes,
        identity_routes=identity_routes,
    )
    _seed_rule(fake_db, _jeopardy_rule())
    result = consumer.handler({"Records": [_record()]}, None)
    assert result == {"batchItemFailures": []}  # acked despite the failure
    assert len(fake_db.tables["notification"]) == 2  # committed anyway


def test_event_with_no_matching_rule_is_ignored(fake_db: FakeDSQL) -> None:
    """No enabled rule references the event type → acked without effect."""
    _stage(fake_db)  # no rules seeded
    result = consumer.handler(
        {
            "Records": [
                _record(
                    "galaxy.product-catalog.ProductSpecificationStateChangeEvent",
                    queue="galaxy-eventhub-notifications-po",
                )
            ]
        },
        None,
    )
    assert result == {"batchItemFailures": []}
    assert fake_db.tables.get("notification", []) == []


def test_duplicate_resolution_yields_one_notification(fake_db: FakeDSQL) -> None:
    """The same user reached by two specifiers → one notification per
    channel (the union dedups on user id)."""
    order_routes, identity_routes = _pm_routes()
    _stage(fake_db, order_routes=order_routes, identity_routes=identity_routes)
    rule = _jeopardy_rule()
    rule["recipient_specifiers"] = [
        {"kind": "projectPm"},
        {"kind": "user", "value": "pm-1"},
    ]
    _seed_rule(fake_db, rule)
    consumer.handler({"Records": [_record()]}, None)
    rows = fake_db.tables["notification"]
    assert len(rows) == 2  # in-app + email — exactly one each
    assert all(r["recipient_user_id"] == "pm-1" for r in rows)


def test_successful_email_delivery_is_recorded(fake_db: FakeDSQL) -> None:
    """Step 9: the send succeeds → the delivery row + the in-app sibling go
    ``sent`` + a state-change outbox row on transition."""
    order_routes, identity_routes = _pm_routes()
    transport = _FakeTransport()
    _stage(
        fake_db,
        transport=transport,
        order_routes=order_routes,
        identity_routes=identity_routes,
    )
    _seed_rule(fake_db, _jeopardy_rule())
    consumer.handler({"Records": [_record()]}, None)
    assert len(transport.sends) == 1
    send = transport.sends[0]
    assert send["to"] == "pm-1@example.internal"
    assert send["subject"] == "Jeopardy on order po-1"
    assert send["correlation_id"] == "corr-abc-123"
    rows = fake_db.tables["notification"]
    email_row = next(r for r in rows if r["channel"] == "email")
    in_app = next(r for r in rows if r["channel"] == "in-app")
    assert email_row["delivery_state"] == "sent"
    assert in_app["delivery_state"] == "sent"  # the sibling mirrors
    attempts = fake_db.tables["notification_delivery_attempt"]
    assert len(attempts) == 1
    assert attempts[0]["kind"] == "auto"
    assert attempts[0]["status"] == "sent"


def test_failing_transport_exhausts_bounded_retries(fake_db: FakeDSQL) -> None:
    """3 attempts (~1 s/2 s backoff), each recorded; exhaustion → ``failed``
    + last error, no further automatic attempts."""
    order_routes, identity_routes = _pm_routes()
    transport = _FakeTransport(fail=True)
    sleeps: list[float] = []
    _stage(
        fake_db,
        transport=transport,
        order_routes=order_routes,
        identity_routes=identity_routes,
    )
    _seed_rule(fake_db, _jeopardy_rule())
    # Patch the sleep seam (the module-level time.sleep call site).
    import notifications.notify as notify_mod

    original = notify_mod.time.sleep
    notify_mod.time.sleep = lambda seconds: sleeps.append(seconds)  # type: ignore[method-assign]
    try:
        consumer.handler({"Records": [_record()]}, None)
    finally:
        notify_mod.time.sleep = original  # type: ignore[method-assign]
    assert len(transport.sends) == 0
    attempts = fake_db.tables["notification_delivery_attempt"]
    assert len(attempts) == 3  # 3 bounded attempts, each recorded
    assert [a["attempt_no"] for a in attempts] == [1, 2, 3]
    assert all(a["status"] == "failed" for a in attempts)
    assert sleeps == [1.0, 2.0]  # ~1 s/2 s backoff
    rows = fake_db.tables["notification"]
    email_row = next(r for r in rows if r["channel"] == "email")
    assert email_row["delivery_state"] == "failed"
    assert email_row["delivery_last_error"]  # the last error recorded
    # The in-app notification exists regardless (the bound path committed).
    assert any(r["channel"] == "in-app" for r in rows)


def test_recipient_without_email_gets_in_app_only(fake_db: FakeDSQL) -> None:
    """A recipient without an email address: no send, no record, not a
    failure (the email row is not created at all)."""
    order_routes, identity_routes = _pm_routes()
    identity_routes["/user/pm-1"] = {
        "id": "pm-1",
        "email": None,
        "status": "active",
        "name": "PM One",
    }
    transport = _FakeTransport()
    _stage(
        fake_db,
        transport=transport,
        order_routes=order_routes,
        identity_routes=identity_routes,
    )
    _seed_rule(fake_db, _jeopardy_rule())
    consumer.handler({"Records": [_record()]}, None)
    rows = fake_db.tables["notification"]
    assert len(rows) == 1  # in-app only
    assert rows[0]["channel"] == "in-app"
    assert transport.sends == []  # no send attempted
    assert fake_db.tables.get("notification_delivery_attempt", []) == []


def test_component_prefix_mismatch_permanent_reject(fake_db: FakeDSQL) -> None:
    """TM-7: a misrouted or forged delivery can never trigger notifications
    through the wrong consumer leg — permanent reject (logged + acked, never
    processed)."""
    order_routes, identity_routes = _pm_routes()
    _stage(fake_db, order_routes=order_routes, identity_routes=identity_routes)
    _seed_rule(fake_db, _jeopardy_rule())
    # An orchestration event arriving on the product-ordering queue.
    result = consumer.handler(
        {
            "Records": [
                _record(
                    "galaxy.orchestration.PlanJeopardyRaisedEvent",
                    queue="galaxy-eventhub-notifications-po",
                )
            ]
        },
        None,
    )
    assert result == {"batchItemFailures": []}  # acked
    assert fake_db.tables.get("notification", []) == []  # never processed


def test_invalid_envelope_permanent_ack(fake_db: FakeDSQL) -> None:
    """Corruption defense: an invalid envelope is a permanent reject (log +
    ack, never retried)."""
    _stage(fake_db)
    bad = {
        "messageId": "m-1",
        "attributes": {"approximateReceiveCount": "1"},
        "body": "not json",
        "eventSourceARN": "arn:aws:sqs:us-east-2:123456789012:galaxy-eventhub-notifications-orch",
    }
    result = consumer.handler({"Records": [bad]}, None)
    assert result == {"batchItemFailures": []}


def test_canary_events_acked_silently(fake_db: FakeDSQL) -> None:
    _stage(fake_db)
    result = consumer.handler(
        {"Records": [_record("galaxy.eventhub.canary.probe")]}, None
    )
    assert result == {"batchItemFailures": []}


def test_task_state_change_retires_checkpoints(fake_db: FakeDSQL) -> None:
    """The freshness branch: a closed task's checkpoints are retired in one
    transaction — the event never produces notifications."""
    from datetime import date

    _stage(fake_db)
    fake_db.tables.setdefault("deadline_sweep_checkpoint", []).append(
        {
            "id": str(uuid.uuid4()),
            "task_id": "t-2",
            "category": "task-due",
            "due_date": date(2026, 12, 20),
            "notified_at": None,
        }
    )
    detail = {
        "specversion": "1.0",
        "id": "ev-9",
        "source": "urn:galaxy:project-management",
        "type": "galaxy.project-management.ProjectTaskStateChangeEvent",
        "subject": "t-2",
        "datacontenttype": "application/json",
        "correlationid": "corr-1",
        "data": {
            "eventId": "ev-9",
            "eventTime": "2026-12-14T10:00:00Z",
            "eventType": "ProjectTaskStateChangeEvent",
            "correlationId": "corr-1",
            "event": {"projectTask": {"id": "t-2", "status": "completed"}},
        },
    }
    result = consumer.handler(
        {
            "Records": [
                _record(
                    "galaxy.project-management.ProjectTaskStateChangeEvent",
                    queue="galaxy-eventhub-notifications-pm",
                    detail=detail,
                )
            ]
        },
        None,
    )
    assert result == {"batchItemFailures": []}
    assert fake_db.tables.get("deadline_sweep_checkpoint", []) == []  # retired
    assert fake_db.tables.get("notification", []) == []  # never notifies


def test_non_terminal_task_state_change_keeps_checkpoints(fake_db: FakeDSQL) -> None:
    from datetime import date

    _stage(fake_db)
    fake_db.tables.setdefault("deadline_sweep_checkpoint", []).append(
        {
            "id": str(uuid.uuid4()),
            "task_id": "t-2",
            "category": "task-due",
            "due_date": date(2026, 12, 20),
            "notified_at": None,
        }
    )
    detail = {
        "specversion": "1.0",
        "id": "ev-9",
        "source": "urn:galaxy:project-management",
        "type": "galaxy.project-management.ProjectTaskStateChangeEvent",
        "subject": "t-2",
        "datacontenttype": "application/json",
        "correlationid": "corr-1",
        "data": {
            "eventId": "ev-9",
            "eventTime": "2026-12-14T10:00:00Z",
            "eventType": "ProjectTaskStateChangeEvent",
            "correlationId": "corr-1",
            "event": {"projectTask": {"id": "t-2", "status": "open"}},
        },
    }
    consumer.handler(
        {
            "Records": [
                _record(
                    "galaxy.project-management.ProjectTaskStateChangeEvent",
                    queue="galaxy-eventhub-notifications-pm",
                    detail=detail,
                )
            ]
        },
        None,
    )
    assert len(fake_db.tables.get("deadline_sweep_checkpoint", [])) == 1


def test_resolution_source_down_fails_the_message(fake_db: FakeDSQL) -> None:
    """D-2: a source DOWN fails the message → SQS redelivery owns the retry
    (the batch item failure), never a silent loss."""
    order_routes, identity_routes = _pm_routes()
    identity_routes["/user/pm-1"] = __import__(
        "notifications.resolution", fromlist=["ResolutionSourceDownError"]
    ).ResolutionSourceDownError("upstream status 503")
    _stage(fake_db, order_routes=order_routes, identity_routes=identity_routes)
    _seed_rule(fake_db, _jeopardy_rule())
    result = consumer.handler({"Records": [_record()]}, None)
    assert len(result["batchItemFailures"]) == 1  # redelivery → DLQ after 5
    assert fake_db.tables.get("notification", []) == []  # nothing committed


def test_unresolved_specifier_recorded_and_event_continues(fake_db: FakeDSQL) -> None:
    """A specifier whose source answers "no one" records an unresolved row
    and the event continues (no notification for that specifier)."""
    _stage(fake_db, order_routes={"/productOrder/po-1": _PM_ORDER}, identity_routes={})
    _seed_rule(fake_db, _jeopardy_rule())
    result = consumer.handler({"Records": [_record()]}, None)
    assert result == {"batchItemFailures": []}
    unresolved = fake_db.tables["notification_unresolved_resolution"]
    assert len(unresolved) == 1
    assert unresolved[0]["specifier_kind"] == "projectPm"
    assert fake_db.tables.get("notification", []) == []
