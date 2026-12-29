"""The deadline sweep + retention (tasks 6.1/6.2 — ADR-0027; design ›
Workflows 2 + 4).

**Sweep mode** (EventBridge Scheduler hourly + the authorized on-demand API
trigger):

1. ``guard-overlap`` — acquire the run (DynamoDB conditional write on the
   fixed ``sweep-run-lock`` item, TTL 30 min; the on-demand trigger's 429
   overlap guard checks the same lock). Checkpointed idempotency means an
   overlap would be harmless anyway; the lock keeps a demo trigger from
   doubling email sends.
2. ``read-tasks`` — paged M2M reads of project-management
   ``GET /projectTask?status=open`` + ``?status=inProgress`` (``fields=
   id,customerProjectId,title,owner,status,dueDate``), client-side filter
   for non-null ``dueDate``.
3. ``per-task`` — **UTC day boundary (pinned, Q11)**: ``today =
   now(UTC).date()``; ``task-due`` matches when ``today <= due_date <=
   today + sweepWindowDays`` (inclusive both ends); ``overdue`` when
   ``due_date < today``. Checkpoint point-lookup ``(task_id, category,
   due_date)`` — present → skip; absent → the **same** rule-evaluation /
   resolution / commit machinery as the event path with the deterministic
   synthetic source id ``sweep:<taskId>:<category>:<dueDate>`` —
   notification rows + checkpoint row + outbox rows in **one transaction**
   per task.
4. ``finish`` — release the lock, emit run metrics.

A project-management outage fails the run; nothing is lost (checkpoints
exist only for committed tasks).

**Retention mode** (``{"mode": "retention"}``, second Scheduler rule
``rate(1 day)``): bounded ``DELETE ... LIMIT 1000`` loops over
``notification``, ``notification_delivery_attempt`` and
``notification_unresolved_resolution`` only — **``deadline_sweep_checkpoint``
is excluded from age-based deletion entirely** (TM-3: retired solely by the
closed-task freshness leg — a 12-month order never re-notifies and a
future-window due-date checkpoint survives).

**Outbox-recovery mode** (``{"mode": "outbox-recovery"}``, third Scheduler
rule ``rate(1 minute)`` — design › Workflows 5; board m-2028): the
announcement-recovery path. This component owns a **dedicated DSQL cluster**,
so the shared event-hub sweeper (shared Foundation cluster only) cannot reach
``notification_outbox``; recovery is component-local. Per run:
``select-eligible`` (unpublished rows older than
``GALAXY_OUTBOX_SWEEP_DELAY_SECONDS``, oldest first, LIMIT 100) →
``republish`` through the **shared ``OutboxBinding.publish`` tail** (the same
``deps.get_publisher`` → HubPublisher path + conditional ``published_at``
mark the consumer's post-commit publish uses — no tail re-implementation,
ADR-0032; per-row containment; **no run lock** — republish is idempotent by
construction) → ``finish`` (run metrics). **Documented divergence:** no
quarantine — the shared sweeper's ``event_sweep_state`` bookkeeping is
hub-owned on the shared cluster, unreachable; a permanently-invalid envelope
retries every minute (contained per row, ``PublishFailures`` metric the
existing hub alarm watches).
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

from aws_lambda_powertools import Metrics
from botocore.exceptions import ClientError
from galaxy_common.db import transaction
from galaxy_common.events import OutboxRow
from galaxy_common.observability import setup_observability

from notifications import config, deps, events, notify, repository, resolution

__all__ = ["handler", "run_outbox_recovery", "run_retention", "run_sweep"]

_observability = setup_observability()
_logger = _observability.logger
_metrics = Metrics()

#: The fixed run-lock item id (TTL 30 min — design › Workflows 2 step 1).
RUN_LOCK_ID = "sweep-run-lock"
RUN_LOCK_TTL_S = 30 * 60

#: The project-management task fields the sweep reads (design › Workflows 2
#: step 2).
_TASK_FIELDS = "id,customerProjectId,title,owner,status,dueDate"

#: The open-task statuses (the sweep's task set).
_OPEN_STATUSES = ("open", "inProgress")


def _acquire_lock() -> bool:
    """The conditional write on the fixed run-lock item; False when a run is
    already in flight (the overlap makes this run a no-op)."""
    try:
        deps.get_run_lock_client().Table(config.run_lock_table()).put_item(
            Item={
                "lock_id": RUN_LOCK_ID,
                "expires_at": int(time.time()) + RUN_LOCK_TTL_S,
            },
            ConditionExpression="attribute_not_exists(lock_id)",
        )
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code == "ConditionalCheckFailedException":
            return False
        raise
    return True


def _release_lock() -> None:
    """Release the run lock (best-effort — the TTL reclaims a stale lock)."""
    try:
        deps.get_run_lock_client().Table(config.run_lock_table()).delete_item(
            Key={"lock_id": RUN_LOCK_ID}
        )
    except ClientError:
        pass


def _read_open_tasks() -> list[dict[str, Any]]:
    """Step 2 — the paged open-task reads (both statuses), client-side
    filtered for non-null ``dueDate``. The two independent status reads run
    concurrently; ``map`` preserves the status order for deterministic output."""
    client = deps.get_pm_client()
    with ThreadPoolExecutor(max_workers=len(_OPEN_STATUSES)) as pool:
        pages = list(
            pool.map(
                lambda status: client.get_paged(
                    "/projectTask", params={"status": status, "fields": _TASK_FIELDS}
                ),
                _OPEN_STATUSES,
            )
        )
    tasks: list[dict[str, Any]] = []
    for page in pages:
        tasks.extend(page)
    return [task for task in tasks if task.get("dueDate")]


def _task_due_date(task: dict[str, Any]) -> Any:
    """The task's ``dueDate`` truncated to its UTC date part (project-
    management stores ``dueDate`` as timestamptz at UTC midnight by its own
    seed convention — Q11)."""
    raw = task.get("dueDate")
    if isinstance(raw, str):
        return datetime.fromisoformat(raw).date()  # Python 3.11+ parses the Z suffix
    if isinstance(raw, datetime):
        return raw.date()
    return raw


def _sweep_rules() -> list[dict[str, Any]]:
    """The enabled sweep-triggered rules (D8 — per run, no cache)."""

    def work(conn: Any) -> list[dict[str, Any]]:
        return [
            rule
            for rule in repository.load_enabled_rules(conn)
            if rule.get("trigger_kind") == "sweep"
        ]

    return transaction(work, provider=deps.get_provider())


def _recover_task_sends(source_ref: str, *, provider: Any) -> None:
    """RC-N2 recovery on the sweep's checkpoint-skip path: a previous run may
    have committed the task's rows + checkpoint and died before the sends —
    re-send any rows still ``pending`` for the synthetic source. Best-effort:
    a recovery failure never fails the run (the next hourly run retries)."""
    try:
        outbox_rows = notify.recover_pending_sends(
            source_ref, provider=provider, sleep=lambda _s: None
        )
        if outbox_rows:
            events.binding(provider).publish(outbox_rows)
    except Exception as exc:  # noqa: BLE001 — best-effort, logged + metric'd
        _logger.warning(
            "stranded-pending recovery failed (the next run retries)",
            extra={
                "outcome": "recovery-failed",
                "source_ref": source_ref,
                "error_type": type(exc).__name__,
            },
        )
        _metrics.add_metric("EmailDeliveryRecoveryFailed", "Count", 1)


def run_sweep(
    *,
    now: Callable[[], datetime] | None = None,
    provider: Any = None,
) -> dict[str, int]:
    """One sweep run; returns the run metrics."""
    clock = now if now is not None else (lambda: datetime.now(UTC))
    if provider is None:
        provider = deps.get_provider()
    started = time.monotonic()
    metrics = {
        "tasks_seen": 0,
        "tasks_notified": 0,
        "skipped_checkpoint": 0,
        "unresolved": 0,
    }

    if not _acquire_lock():
        _metrics.add_metric("SweepOverlapSkipped", "Count", 1)
        return metrics
    notified_tasks: set[str] = set()
    try:
        tasks = _read_open_tasks()
        metrics["tasks_seen"] = len(tasks)
        rules = _sweep_rules()
        today = clock().date()
        default_window = config.sweep_default_window_days()

        for task in tasks:
            task_id = str(task.get("id", ""))
            if not task_id:
                continue
            due_date = _task_due_date(task)
            if due_date is None:
                continue
            task_context = {
                "id": task_id,
                "title": task.get("title"),
                "owner": task.get("owner"),
                "due_date": due_date,
                "customer_project_id": task.get("customerProjectId"),
            }
            for rule in rules:
                category = str(rule["category"])
                if category == "task-due":
                    window = rule.get("sweep_window_days")
                    if window is None:
                        window = default_window
                    if not (today <= due_date <= today + timedelta(days=int(window))):
                        continue
                elif category == "overdue":
                    if not (due_date < today):
                        continue
                else:  # pragma: no cover — the CHECK constrains the categories
                    continue

                # The checkpoint point lookup — present → skip.
                def lookup(
                    conn: Any,
                    task_id: str = task_id,
                    category: str = category,
                    due_date: Any = due_date,
                ) -> bool:
                    return repository.checkpoint_exists(
                        conn, task_id, category, due_date
                    )

                if transaction(lookup, provider=provider):
                    metrics["skipped_checkpoint"] += 1
                    # RC-N2: a previous run may have committed this task's
                    # rows + checkpoint and died before the sends — recover
                    # any rows still pending for this synthetic source
                    # (best-effort; the next hourly run retries).
                    _recover_task_sends(
                        f"sweep:{task_id}:{category}:{due_date.isoformat()}",
                        provider=provider,
                    )
                    continue

                # The SAME resolution/commit machinery as the event path —
                # the deterministic synthetic source id (ADR-0027).
                context = resolution.EventContext(
                    source_ref=f"sweep:{task_id}:{category}:{due_date.isoformat()}",
                    # The sweep starts this flow, and the hub rejects an
                    # envelope without a correlation id.
                    correlation_id=str(uuid.uuid4()),
                    task=task_context,
                )
                result = resolution.resolve_specifiers(
                    rule.get("recipient_specifiers") or [], context
                )
                metrics["unresolved"] += len(result.unresolved)

                plan = notify.NotificationPlan(
                    rule=rule,
                    source_event_id=f"sweep:{task_id}:{category}:{due_date.isoformat()}",
                    correlation_id=context.correlation_id,
                    recipients=result.recipients,
                    unresolved=result.unresolved,
                    project_id=task_context.get("customer_project_id"),
                    task=task_context,
                )

                # One transaction per task: notification rows + checkpoint +
                # outbox rows (ADR-0027 — restarts never re-notify). The
                # checkpoint is written ONLY when the task notified someone
                # (design › Risks: "checkpoints exist only for successfully
                # notified tasks") — an owner assigned later gets notified
                # on the next sweep; the unresolved gap is recorded either
                # way.
                def inside(
                    conn: Any,
                    task_id: str = task_id,
                    category: str = category,
                    due_date: Any = due_date,
                ) -> None:
                    repository.insert_checkpoint(conn, task_id, category, due_date)

                created = notify.commit_plan_single(
                    plan,
                    inside_tx=inside if result.recipients else None,
                    provider=provider,
                )
                if result.recipients:
                    # RC-N5: the metric counts TASKS, not (task, rule) pairs
                    # — a task notified by two rules counts once.
                    notified_tasks.add(task_id)
                outbox_rows = [row for item in created for row in item.outbox_rows]
                if outbox_rows:
                    events.binding(provider).publish(outbox_rows)
                for item in created:
                    if item.in_app_row is not None:
                        from notifications import announce

                        announce.announce_live(item.recipient.user_id, item.in_app_row)
                notify.send_emails(created, provider=provider, sleep=lambda _s: None)
    finally:
        _release_lock()

    metrics["tasks_notified"] = len(notified_tasks)
    duration_ms = int((time.monotonic() - started) * 1000)
    _metrics.add_metric("SweepDuration", "Milliseconds", duration_ms)
    _metrics.add_metric("SweepTasksNotified", "Count", metrics["tasks_notified"])
    return metrics


def run_retention(
    *, provider: Any = None, now: Callable[[], datetime] | None = None
) -> dict[str, int]:
    """The retention mode (TM-3): bounded DELETE loops over the three
    age-retained tables — **checkpoints are excluded entirely**. Returns
    ``{table: deleted}``."""
    clock = now if now is not None else (lambda: datetime.now(UTC))
    if provider is None:
        provider = deps.get_provider()
    cutoff = clock() - timedelta(days=config.notification_retention_days())
    deleted: dict[str, int] = {}
    for table in repository.RETENTION_TABLES:
        total = 0
        while True:

            def work(conn: Any, table: str = table) -> int:
                return repository.delete_older_than(conn, table, cutoff)

            count = transaction(work, provider=provider)
            assert isinstance(count, int)
            total += count
            if count == 0:
                break
        deleted[table] = total
        _metrics.add_metric("RetentionDeleted", "Count", total)
    return deleted


def run_outbox_recovery(
    *, provider: Any = None, now: Callable[[], datetime] | None = None
) -> dict[str, int]:
    """The outbox-recovery mode (design › Workflows 5 — board m-2028):
    republish the unpublished ``notification_outbox`` rows through the
    **shared** :class:`~galaxy_common.outbox.OutboxBinding` tail — the same
    ``deps.get_publisher`` → HubPublisher path + conditional ``published_at``
    mark the consumer's post-commit publish uses (no tail re-implementation,
    ADR-0032). **No run lock**: republish is idempotent by construction (the
    conditional mark; a double-publish is effect-free via consumer dedupe on
    ``eventId``), so a concurrent deadline-sweep run is harmless. Per-row
    containment lives in the shared tail (a failing row is logged + metric'd
    ``PublishFailures`` and the loop continues). **No quarantine** — the
    shared sweeper's ``event_sweep_state`` bookkeeping is hub-owned on the
    shared cluster, unreachable (documented divergence). Returns the run
    metrics ``{swept, republished, failures}``.
    """
    clock = now if now is not None else (lambda: datetime.now(UTC))
    if provider is None:
        provider = deps.get_provider()
    cutoff = clock() - timedelta(seconds=config.outbox_sweep_delay_seconds())

    # select-eligible — unpublished rows older than the cutoff, oldest
    # first, bounded (LIMIT 100; cutoff + limit bound parameters).
    def work(conn: Any) -> list[tuple[str, Any]]:
        return repository.select_unpublished_outbox(conn, cutoff)

    selected = transaction(work, provider=provider)
    outbox_rows = [
        OutboxRow(id=row_id, envelope=envelope) for row_id, envelope in selected
    ]

    # republish — the shared tail (per-row containment, PublishFailures
    # metric, conditional mark in its own transaction per row).
    events.binding(provider).publish(outbox_rows)

    # finish — run metrics. The shared tail already metric'd each failed row
    # as PublishFailures; the run-level republished count comes from the
    # conditional mark (a row the tail published is marked; a failed row
    # stays unpublished for the next run).
    ids = [row.id for row in outbox_rows]
    republished = 0
    if ids:

        def count(conn: Any) -> int:
            return repository.count_marked_outbox(conn, ids)

        republished = transaction(count, provider=provider)

    metrics = {
        "swept": len(outbox_rows),
        "republished": republished,
        "failures": len(outbox_rows) - republished,
    }
    _metrics.add_metric("OutboxRecoverySwept", "Count", metrics["swept"])
    _metrics.add_metric("OutboxRecoveryRepublished", "Count", metrics["republished"])
    _metrics.add_metric("OutboxRecoveryFailures", "Count", metrics["failures"])
    return metrics


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """The sweep Lambda entry: ``{"mode": "retention"}`` → retention;
    ``{"mode": "outbox-recovery"}`` → the outbox-recovery mode (design ›
    Workflows 5); the scheduled run and ``{"mode": "on-demand"}`` → the
    sweep."""
    mode = ""
    if isinstance(event, dict):
        mode = str(event.get("mode", ""))
    if mode == "retention":
        deleted = run_retention()
        return {"status": "retention-complete", "deleted": deleted}
    if mode == "outbox-recovery":
        result = run_outbox_recovery()
        return {"status": "outbox-recovery-complete", **result}
    metrics = run_sweep()
    return {"status": "sweep-complete", **metrics}
