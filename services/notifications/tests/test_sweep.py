"""Sweep tests (tasks 6.1 + 6.2 — ADR-0027): the window edges, the
once-per-due-date guarantee, the overdue leg, the due-date re-open, the
overlap lock, the outage path and the retention mode (checkpoints exempt —
TM-3)."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from fakedb import FakeDSQL

from notifications import deps, sweep


class _FakeRunLockTable:
    """The run-lock table fake (conditional write semantics)."""

    def __init__(self) -> None:
        self.held = False
        self.released = False

    def put_item(self, *, Item: dict[str, Any], ConditionExpression: str) -> None:
        from botocore.exceptions import ClientError

        if self.held:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem"
            )
        self.held = True

    def delete_item(self, *, Key: dict[str, Any]) -> None:
        self.held = False
        self.released = True

    def get_item(self, *, Key: dict[str, Any]) -> dict[str, Any]:
        return {"Item": {"lock_id": Key["lock_id"]}} if self.held else {}


class _FakeDdb:
    def __init__(self, table: _FakeRunLockTable):
        self._table = table

    def Table(self, name: str) -> _FakeRunLockTable:
        return self._table


class _FakePmClient:
    """The project-management read client fake (paged task reads)."""

    def __init__(self, tasks: list[dict[str, Any]], *, down: bool = False):
        self.tasks = tasks
        self.down = down
        self.reads: list[dict[str, Any]] = []

    def get_paged(
        self,
        path: str,
        *,
        params: dict[str, str] | None = None,
        correlation_id: str | None = None,
    ) -> list[dict[str, Any]]:
        self.reads.append({"path": path, "params": params})
        if self.down:
            from notifications.resolution import ResolutionSourceDownError

            raise ResolutionSourceDownError("upstream status 503")
        status = (params or {}).get("status")
        return [t for t in self.tasks if t.get("status") == status]


def _stage(
    fake_db: FakeDSQL, tasks: list[dict[str, Any]], *, down: bool = False
) -> _FakeRunLockTable:
    lock = _FakeRunLockTable()
    deps.set_run_lock_client(_FakeDdb(lock))
    deps.set_pm_client(_FakePmClient(tasks, down=down))
    deps.set_appsync(None)
    deps.set_transport(_FakeTransport())
    return lock


class _FakeTransport:
    def __init__(self) -> None:
        self.sends: list[dict[str, Any]] = []

    def send(self, **kwargs: Any) -> None:
        self.sends.append(kwargs)


def _sweep_rule(category: str = "task-due", window: int | None = 3) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "name": f"{category}-owner",
        "category": category,
        "trigger_kind": "sweep",
        "event_types": [],
        "payload_filter": {},
        "sweep_window_days": window,
        "channels": ["in-app"],
        "recipient_specifiers": [{"kind": "taskOwner"}],
        "severity": "info",
        "in_app_title_template": "Task due: {{task.title}}",
        "in_app_body_template": "Task {{task.title}} ({{task.id}}) is due on {{task.dueDate}}.",
        "email_subject_template": "s",
        "email_body_template": "e",
        "enabled": True,
        "created_at": None,
        "updated_at": None,
    }


def _seed_sweep_rule(fake_db: FakeDSQL, rule: dict[str, Any]) -> None:
    fake_db.tables.setdefault("notification_rule", []).append(dict(rule))


def _task(
    task_id: str, due: date, *, owner: str | None = "pm-3", status: str = "open"
) -> dict[str, Any]:
    return {
        "id": task_id,
        "customerProjectId": "proj-1",
        "title": f"Task {task_id}",
        "owner": owner,
        "status": status,
        "dueDate": datetime(due.year, due.month, due.day, tzinfo=UTC),
    }


TODAY = date(2026, 12, 16)


def _clock() -> datetime:
    return datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)


def test_task_within_the_window_produces_one_due_notification(
    fake_db: FakeDSQL,
) -> None:
    """The spec scenario: a task due +2 days (window 3) produces one
    task-due notification for its owner, with the synthetic source id."""
    _stage(fake_db, [_task("t-2", TODAY + timedelta(days=2))])
    _seed_sweep_rule(fake_db, _sweep_rule())
    metrics = sweep.run_sweep(now=_clock)
    assert metrics["tasks_notified"] == 1
    rows = fake_db.tables["notification"]
    assert len(rows) == 1
    assert rows[0]["recipient_user_id"] == "pm-3"
    assert rows[0]["category"] == "task-due"
    assert (
        rows[0]["source_event_id"]
        == f"sweep:t-2:task-due:{(TODAY + timedelta(days=2)).isoformat()}"
    )
    assert rows[0]["task_id"] == "t-2"
    # The checkpoint was written in the same transaction.
    checkpoints = fake_db.tables["deadline_sweep_checkpoint"]
    assert len(checkpoints) == 1
    assert checkpoints[0]["task_id"] == "t-2"
    assert checkpoints[0]["due_date"] == TODAY + timedelta(days=2)
    # The announcement left via the outbox.
    assert len(fake_db.tables.get("notification_outbox", [])) == 1


def test_second_sweep_does_not_re_notify_the_same_due_date(fake_db: FakeDSQL) -> None:
    """The once-per-due-date guarantee: the checkpoint makes the second run
    silent."""
    _stage(fake_db, [_task("t-2", TODAY + timedelta(days=2))])
    _seed_sweep_rule(fake_db, _sweep_rule())
    sweep.run_sweep(now=_clock)
    metrics = sweep.run_sweep(now=_clock)
    assert metrics["tasks_notified"] == 0
    assert metrics["skipped_checkpoint"] == 1
    assert len(fake_db.tables["notification"]) == 1  # unchanged


def test_checkpoint_skip_recovers_stranded_pending_email(
    fake_db: FakeDSQL,
) -> None:
    """RC-N2 on the sweep path: a previous run committed the task's rows +
    checkpoint and died before the sends — the next run's checkpoint-skip leg
    re-sends the stranded pending email (the checkpoint alone would otherwise
    skip the task forever)."""
    _stage(fake_db, [_task("t-2", TODAY + timedelta(days=2))])
    _seed_sweep_rule(fake_db, _sweep_rule())
    source = f"sweep:t-2:task-due:{(TODAY + timedelta(days=2)).isoformat()}"
    # The stranded state: the checkpoint + the in-app row committed, the
    # email row still pending (the crashed run died before the sends).
    fake_db.tables.setdefault("deadline_sweep_checkpoint", []).append(
        {
            "id": str(uuid.uuid4()),
            "task_id": "t-2",
            "category": "task-due",
            "due_date": TODAY + timedelta(days=2),
            "notified_at": datetime.now(UTC),
        }
    )
    base: dict[str, Any] = {
        "recipient_user_id": "pm-3",
        "category": "task-due",
        "severity": "info",
        "rule_id": str(uuid.uuid4()),
        "rule_name": "task-due-owner",
        "order_id": None,
        "project_id": "proj-1",
        "task_id": "t-2",
        "task_title": "Task t-2",
        "task_due_date": TODAY + timedelta(days=2),
        "source_event_id": source,
        "correlation_id": "",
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
                title="Task due: Task t-2",
                body="Task Task t-2 (t-2) is due.",
                recipient_email=None,
                delivery_state=None,
            ),
            dict(
                base,
                id=str(uuid.uuid4()),
                channel="email",
                title="Task due: Task t-2",
                body="Task Task t-2 is due.",
                recipient_email="pm-3@example.internal",
                delivery_state="pending",
            ),
        ]
    )
    metrics = sweep.run_sweep(now=_clock)
    assert metrics["skipped_checkpoint"] == 1
    assert metrics["tasks_notified"] == 0  # the checkpoint skipped the task
    transport = deps.get_transport()
    assert len(transport.sends) == 1  # the stranded send recovered
    assert transport.sends[0]["to"] == "pm-3@example.internal"
    email_row = next(
        r for r in fake_db.tables["notification"] if r["channel"] == "email"
    )
    assert email_row["delivery_state"] == "sent"


def test_overdue_task_is_notified_once(fake_db: FakeDSQL) -> None:
    """Overdue: ``due_date < today`` → one notification (once)."""
    _stage(fake_db, [_task("t-3", TODAY - timedelta(days=1))])
    _seed_sweep_rule(fake_db, _sweep_rule(category="overdue", window=None))
    metrics = sweep.run_sweep(now=_clock)
    assert metrics["tasks_notified"] == 1
    rows = fake_db.tables["notification"]
    assert rows[0]["category"] == "overdue"
    # A second run is silent.
    metrics2 = sweep.run_sweep(now=_clock)
    assert metrics2["tasks_notified"] == 0


def test_due_date_change_reopens_notification(fake_db: FakeDSQL) -> None:
    """A due-date change is a NEW checkpoint key → one further
    notification (no invalidation logic)."""
    _stage(fake_db, [_task("t-2", TODAY + timedelta(days=2))])
    _seed_sweep_rule(fake_db, _sweep_rule())
    sweep.run_sweep(now=_clock)
    assert len(fake_db.tables["notification"]) == 1
    # The task's due date moves within the window (the PM PATCH leg) —
    # a NEW checkpoint key re-opens notification.
    deps.set_pm_client(_FakePmClient([_task("t-2", TODAY + timedelta(days=3))]))
    metrics = sweep.run_sweep(now=_clock)
    assert metrics["tasks_notified"] == 1  # the new key re-opens
    assert len(fake_db.tables["notification"]) == 2
    assert len(fake_db.tables["deadline_sweep_checkpoint"]) == 2


def test_window_edges(fake_db: FakeDSQL) -> None:
    """The pinned UTC-day window edges (Q11): due exactly today → notify;
    exactly ``today + window`` → notify; ``today + window + 1`` → none."""
    window = 3
    tasks = [
        _task("t-today", TODAY),
        _task("t-edge", TODAY + timedelta(days=window)),
        _task("t-outside", TODAY + timedelta(days=window + 1)),
    ]
    _stage(fake_db, tasks)
    _seed_sweep_rule(fake_db, _sweep_rule(window=window))
    metrics = sweep.run_sweep(now=_clock)
    assert metrics["tasks_notified"] == 2  # today + edge; outside → none
    notified = {row["task_id"] for row in fake_db.tables["notification"]}
    assert notified == {"t-today", "t-edge"}


def test_overdue_by_one_day_notifies(fake_db: FakeDSQL) -> None:
    _stage(fake_db, [_task("t-1", TODAY - timedelta(days=1))])
    _seed_sweep_rule(fake_db, _sweep_rule(category="overdue", window=None))
    metrics = sweep.run_sweep(now=_clock)
    assert metrics["tasks_notified"] == 1


def test_overlap_lock_makes_a_second_concurrent_run_a_noop(fake_db: FakeDSQL) -> None:
    """The DynamoDB run lock: a second concurrent run is a no-op."""
    lock = _stage(fake_db, [_task("t-2", TODAY + timedelta(days=2))])
    _seed_sweep_rule(fake_db, _sweep_rule())
    # Simulate a run in flight: the lock is held.
    lock.held = True
    metrics = sweep.run_sweep(now=_clock)
    assert metrics["tasks_notified"] == 0
    assert metrics["tasks_seen"] == 0  # the run never read tasks
    assert fake_db.tables.get("notification", []) == []


def test_lock_is_released_after_the_run(fake_db: FakeDSQL) -> None:
    lock = _stage(fake_db, [])
    _seed_sweep_rule(fake_db, _sweep_rule())
    sweep.run_sweep(now=_clock)
    assert lock.released


def test_outage_writes_no_checkpoints(fake_db: FakeDSQL) -> None:
    """A project-management outage fails the run; nothing is lost —
    checkpoints exist only for committed tasks."""
    _stage(fake_db, [_task("t-2", TODAY + timedelta(days=2))], down=True)
    _seed_sweep_rule(fake_db, _sweep_rule())
    from notifications.resolution import ResolutionSourceDownError

    with pytest.raises(ResolutionSourceDownError):
        sweep.run_sweep(now=_clock)
    assert fake_db.tables.get("deadline_sweep_checkpoint", []) == []
    assert fake_db.tables.get("notification", []) == []


def test_task_without_owner_records_unresolved_and_no_checkpoint(
    fake_db: FakeDSQL,
) -> None:
    """t-1 (no owner): the unresolved gap is recorded; NO checkpoint (a
    checkpoint exists only for committed tasks — an owner assigned later
    gets notified on the next sweep)."""
    _stage(fake_db, [_task("t-1", TODAY + timedelta(days=2), owner=None)])
    _seed_sweep_rule(fake_db, _sweep_rule())
    metrics = sweep.run_sweep(now=_clock)
    assert metrics["tasks_notified"] == 0
    unresolved = fake_db.tables["notification_unresolved_resolution"]
    assert len(unresolved) == 1
    assert unresolved[0]["specifier_kind"] == "taskOwner"
    assert fake_db.tables.get("deadline_sweep_checkpoint", []) == []


# --------------------------------------------------------------------------
# Retention (task 6.2 — TM-3)
# --------------------------------------------------------------------------


def test_retention_never_touches_checkpoints(fake_db: FakeDSQL) -> None:
    """TM-3: ``deadline_sweep_checkpoint`` is excluded from age-based
    deletion entirely — a >180-day-old open overdue task's checkpoint
    survives."""
    _stage(fake_db, [])
    old = datetime.now(UTC) - timedelta(days=400)
    fake_db.tables.setdefault("deadline_sweep_checkpoint", []).append(
        {
            "id": str(uuid.uuid4()),
            "task_id": "t-old",
            "category": "overdue",
            "due_date": date(2025, 11, 11),
            "notified_at": old,
            "created_at": old,
        }
    )
    deleted = sweep.run_retention()
    assert "deadline_sweep_checkpoint" not in deleted  # never a target
    assert len(fake_db.tables["deadline_sweep_checkpoint"]) == 1  # survives


def test_retention_deletes_old_rows_and_terminates(fake_db: FakeDSQL) -> None:
    _stage(fake_db, [])
    old = datetime.now(UTC) - timedelta(days=200)
    recent = datetime.now(UTC)
    for index in range(3):
        fake_db.tables.setdefault("notification", []).append(
            {
                "id": str(uuid.uuid4()),
                "recipient_user_id": "pm-1",
                "channel": "in-app",
                "category": "jeopardy",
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
                "source_event_id": f"ev-{index}",
                "correlation_id": "c",
                "recipient_email": None,
                "state": "unread",
                "delivery_state": None,
                "delivery_last_error": None,
                "delivery_updated_at": None,
                "created_at": old if index < 2 else recent,
                "read_at": None,
                "updated_at": old if index < 2 else recent,
            }
        )
    deleted = sweep.run_retention()
    assert deleted["notification"] == 2  # the two old rows
    assert len(fake_db.tables["notification"]) == 1  # the recent row survives


def test_retention_mode_dispatch(fake_db: FakeDSQL) -> None:
    """The second Scheduler rule invokes the same function with
    ``{"mode": "retention"}``."""
    _stage(fake_db, [])
    result = sweep.handler({"mode": "retention"}, None)
    assert result["status"] == "retention-complete"
    result2 = sweep.handler({}, None)
    assert result2["status"] == "sweep-complete"
