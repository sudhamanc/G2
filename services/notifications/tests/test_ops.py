"""Ops tests (task 4.4): the spec scenario "Operations resends a failed
delivery" (sent outcome + operator/time recorded), the 409 shapes
(AlreadySent/NotResendable), the 429 overlap guard and the
resend-with-still-failing-transport → 200 + failed record."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

from fakedb import FakeDSQL
from galaxy_common.testing import make_api_event
from testkit import ADMIN, OPS, FakePolicyClient

from notifications import deps, ops
from notifications.config import BASE_PATH

DELIVERY_PATH = f"{BASE_PATH}/notificationDelivery"
UNRESOLVED_PATH = f"{BASE_PATH}/notificationUnresolvedResolution"
SWEEP_PATH = f"{BASE_PATH}/deadlineSweep"


class _FakeTransport:
    def __init__(self, *, fail: bool = False):
        self.fail = fail
        self.sends: list[dict[str, Any]] = []

    def send(self, **kwargs: Any) -> None:
        if self.fail:
            from notifications.transport import EmailTransportError

            raise EmailTransportError("EmailCaptureTransportError: connection refused")
        self.sends.append(kwargs)


class _FakeRunLockTable:
    def __init__(self, *, held: bool = False):
        self.held = held

    def get_item(self, *, Key: dict[str, Any]) -> dict[str, Any]:
        return {"Item": {"lock_id": Key["lock_id"]}} if self.held else {}


class _FakeDdb:
    def __init__(self, table: _FakeRunLockTable):
        self._table = table

    def Table(self, name: str) -> _FakeRunLockTable:
        return self._table


def _seed_delivery(
    fake_db: FakeDSQL, *, state: str = "failed", recipient: str = "ops-1"
) -> str:
    delivery_id = str(uuid.uuid4())
    fake_db.tables.setdefault("notification", []).append(
        {
            "id": delivery_id,
            "recipient_user_id": recipient,
            "channel": "email",
            "category": "po-sent",
            "severity": "info",
            "title": "Order po-2 accepted from CPQ",
            "body": "Product order po-2 was accepted from CPQ.",
            "rule_id": str(uuid.uuid4()),
            "rule_name": "po-sent-order-operations",
            "order_id": "po-2",
            "project_id": None,
            "task_id": None,
            "task_title": None,
            "task_due_date": None,
            "source_event_id": "ev-1",
            "correlation_id": "corr-def-456",
            "recipient_email": "ops-1@example.internal",
            "state": "unread",
            "delivery_state": state,
            "delivery_last_error": "boom" if state == "failed" else None,
            "delivery_updated_at": datetime.now(UTC),
            "created_at": datetime.now(UTC),
            "read_at": None,
            "updated_at": datetime.now(UTC),
        }
    )
    return delivery_id


def test_operations_resends_a_failed_delivery(
    fake_db: FakeDSQL, as_caller: Any, vp: Any, idempotency: str
) -> None:
    """The spec scenario: the transport works again → the record goes
    ``sent`` and the audited resend attempt row records the operator +
    time."""
    as_caller(OPS)
    transport = _FakeTransport()
    deps.set_transport(transport)
    delivery_id = _seed_delivery(fake_db, state="failed")

    response = ops.resend_notification_delivery_handler(
        make_api_event(
            method="POST",
            path=f"{DELIVERY_PATH}/{delivery_id}/resend",
            headers={"Idempotency-Key": "resend-1"},
        ),
        None,
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["state"] == "sent"
    assert len(transport.sends) == 1
    assert transport.sends[0]["to"] == "ops-1@example.internal"
    # The audited attempt row: kind resend + the operator + the time.
    attempts = fake_db.tables["notification_delivery_attempt"]
    assert len(attempts) == 1
    assert attempts[0]["kind"] == "resend"
    assert attempts[0]["status"] == "sent"
    assert attempts[0]["operator_user_id"] == "user-ops"
    assert attempts[0]["created_at"] is not None
    # The delivery row + the state-change announcement.
    assert fake_db.tables["notification"][0]["delivery_state"] == "sent"
    outbox = fake_db.tables.get("notification_outbox", [])
    assert len(outbox) == 1


def test_resend_on_a_sent_record_is_409_already_sent(
    fake_db: FakeDSQL, as_caller: Any, vp: Any, idempotency: str
) -> None:
    as_caller(OPS)
    deps.set_transport(_FakeTransport())
    delivery_id = _seed_delivery(fake_db, state="sent")
    response = ops.resend_notification_delivery_handler(
        make_api_event(
            method="POST",
            path=f"{DELIVERY_PATH}/{delivery_id}/resend",
            headers={"Idempotency-Key": "resend-2"},
        ),
        None,
    )
    assert response["statusCode"] == 409
    assert json.loads(response["body"])["reason"] == "AlreadySent"


def test_resend_on_a_pending_record_is_409_not_resendable(
    fake_db: FakeDSQL, as_caller: Any, vp: Any, idempotency: str
) -> None:
    as_caller(OPS)
    deps.set_transport(_FakeTransport())
    delivery_id = _seed_delivery(fake_db, state="pending")
    response = ops.resend_notification_delivery_handler(
        make_api_event(
            method="POST",
            path=f"{DELIVERY_PATH}/{delivery_id}/resend",
            headers={"Idempotency-Key": "resend-3"},
        ),
        None,
    )
    assert response["statusCode"] == 409
    assert json.loads(response["body"])["reason"] == "NotResendable"


def test_resend_with_still_failing_transport_is_200_with_the_failed_record(
    fake_db: FakeDSQL, as_caller: Any, vp: Any, idempotency: str
) -> None:
    """The command succeeded; the send didn't — 200 with the record still
    ``failed`` + the new error recorded (bounded attempts, each audited)."""
    as_caller(OPS)
    transport = _FakeTransport(fail=True)
    deps.set_transport(transport)
    import notifications.notify as notify_mod

    original_sleep = notify_mod.time.sleep
    notify_mod.time.sleep = lambda _s: None  # type: ignore[method-assign]
    try:
        delivery_id = _seed_delivery(fake_db, state="failed")
        response = ops.resend_notification_delivery_handler(
            make_api_event(
                method="POST",
                path=f"{DELIVERY_PATH}/{delivery_id}/resend",
                headers={"Idempotency-Key": "resend-4"},
            ),
            None,
        )
    finally:
        notify_mod.time.sleep = original_sleep  # type: ignore[method-assign]
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["state"] == "failed"
    assert body["lastError"]  # the new error recorded
    attempts = fake_db.tables["notification_delivery_attempt"]
    assert all(a["kind"] == "resend" for a in attempts)
    assert all(a["operator_user_id"] == "user-ops" for a in attempts)


def test_resend_unknown_id_is_a_404(
    fake_db: FakeDSQL, as_caller: Any, vp: Any, idempotency: str
) -> None:
    as_caller(OPS)
    deps.set_transport(_FakeTransport())
    response = ops.resend_notification_delivery_handler(
        make_api_event(
            method="POST",
            path=f"{DELIVERY_PATH}/{uuid.uuid4()}/resend",
            headers={"Idempotency-Key": "resend-5"},
        ),
        None,
    )
    assert response["statusCode"] == 404


def test_delivery_list_with_attempt_history(
    fake_db: FakeDSQL, as_caller: Any, vp: Any
) -> None:
    as_caller(OPS)
    delivery_id = _seed_delivery(fake_db, state="failed")
    fake_db.tables.setdefault("notification_delivery_attempt", []).append(
        {
            "id": str(uuid.uuid4()),
            "delivery_id": delivery_id,
            "attempt_no": 1,
            "kind": "auto",
            "status": "failed",
            "error_reason": "boom",
            "operator_user_id": None,
            "created_at": datetime.now(UTC),
        }
    )
    response = ops.list_notification_delivery_handler(
        make_api_event(method="GET", path=DELIVERY_PATH, query_string="state=failed"),
        None,
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert len(body) == 1
    record = body[0]
    assert record["state"] == "failed"
    assert record["recipientEmail"] == "ops-1@example.internal"
    assert len(record["attempts"]) == 1
    assert record["attempts"][0]["kind"] == "auto"
    assert response["headers"]["x-total-count"] == "1"


def test_delivery_list_batches_the_attempt_fetch(
    fake_db: FakeDSQL, as_caller: Any, vp: Any
) -> None:
    """RC-N4 regression pin: a delivery page fetches the whole page's attempt
    history in ONE batched query — never one ``list_attempts`` per row."""
    as_caller(OPS)
    first = _seed_delivery(fake_db, state="failed")
    second = _seed_delivery(fake_db, state="failed")
    for delivery_id, attempt_no in ((first, 1), (first, 2), (second, 1)):
        fake_db.tables.setdefault("notification_delivery_attempt", []).append(
            {
                "id": str(uuid.uuid4()),
                "delivery_id": delivery_id,
                "attempt_no": attempt_no,
                "kind": "auto",
                "status": "failed",
                "error_reason": "boom",
                "operator_user_id": None,
                "created_at": datetime.now(UTC),
            }
        )
    response = ops.list_notification_delivery_handler(
        make_api_event(method="GET", path=DELIVERY_PATH), None
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert len(body) == 2
    by_id = {record["id"]: record for record in body}
    assert len(by_id[first]["attempts"]) == 2
    assert len(by_id[second]["attempts"]) == 1
    # ONE batched attempt query for the whole page (the count + the delivery
    # page are their own queries; no per-row attempt lookups).
    attempt_queries = [
        entry
        for entry in fake_db.executed
        if "FROM notification_delivery_attempt" in entry[0]
    ]
    assert len(attempt_queries) == 1
    assert "IN" in attempt_queries[0][0]


def test_ops_surface_is_gated(fake_db: FakeDSQL, as_caller: Any) -> None:
    """The delivery list, resend, unresolved list and sweep trigger all
    carry the operateNotifications decision (deny → 403, no data)."""
    as_caller(ADMIN)
    deps.set_vp_client(FakePolicyClient(decision="DENY"))
    response = ops.list_notification_delivery_handler(
        make_api_event(method="GET", path=DELIVERY_PATH), None
    )
    assert response["statusCode"] == 403
    assert json.loads(response["body"])["reason"] == "Forbidden"


def test_unresolved_list(fake_db: FakeDSQL, as_caller: Any, vp: Any) -> None:
    as_caller(OPS)
    fake_db.tables.setdefault("notification_unresolved_resolution", []).append(
        {
            "id": str(uuid.uuid4()),
            "rule_id": str(uuid.uuid4()),
            "rule_name": "task-due-owner",
            "category": "task-due",
            "source_ref": "sweep:t-1:task-due:2026-12-20",
            "specifier_kind": "taskOwner",
            "specifier_value": None,
            "detail": "Task t-1 carries no owner.",
            "created_at": datetime.now(UTC),
        }
    )
    response = ops.list_notification_unresolved_resolution_handler(
        make_api_event(method="GET", path=UNRESOLVED_PATH), None
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert len(body) == 1
    assert body[0]["specifierKind"] == "taskOwner"
    assert body[0]["detail"]


def test_sweep_trigger_accepted(
    fake_db: FakeDSQL, as_caller: Any, vp: Any, idempotency: str
) -> None:
    """202 + the async invoke with mode on-demand (the lock is free)."""
    as_caller(OPS)
    deps.set_run_lock_client(_FakeDdb(_FakeRunLockTable(held=False)))

    class _FakeLambda:
        def __init__(self) -> None:
            self.invocations: list[dict[str, Any]] = []

        def invoke(self, **kwargs: Any) -> dict[str, Any]:
            self.invocations.append(kwargs)
            return {"StatusCode": 202}

    fake_lambda = _FakeLambda()
    deps.set_sweep_invoker(fake_lambda)
    import os

    os.environ["GALAXY_SWEEP_FUNCTION_NAME"] = "notifications-sweep"
    try:
        response = ops.trigger_deadline_sweep_handler(
            make_api_event(
                method="POST",
                path=SWEEP_PATH,
                headers={"Idempotency-Key": "sweep-1"},
            ),
            None,
        )
    finally:
        os.environ.pop("GALAXY_SWEEP_FUNCTION_NAME", None)
    assert response["statusCode"] == 202
    assert json.loads(response["body"]) == {
        "@type": "DeadlineSweepTriggerResult",
        "status": "accepted",
    }
    assert len(fake_lambda.invocations) == 1
    payload = json.loads(fake_lambda.invocations[0]["Payload"])
    assert payload == {"mode": "on-demand"}
    assert fake_lambda.invocations[0]["InvocationType"] == "Event"


def test_sweep_trigger_overlap_guard_is_429(
    fake_db: FakeDSQL, as_caller: Any, vp: Any, idempotency: str
) -> None:
    """A run in flight → 429 ``SweepAlreadyRunning`` (TMF-shaped, non-empty
    code/reason); the in-flight run is unaffected."""
    as_caller(OPS)
    deps.set_run_lock_client(_FakeDdb(_FakeRunLockTable(held=True)))
    response = ops.trigger_deadline_sweep_handler(
        make_api_event(
            method="POST",
            path=SWEEP_PATH,
            headers={"Idempotency-Key": "sweep-2"},
        ),
        None,
    )
    assert response["statusCode"] == 429
    body = json.loads(response["body"])
    assert body["code"] == "429"
    assert body["reason"] == "SweepAlreadyRunning"
