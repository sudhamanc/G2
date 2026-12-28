"""The notification commit machinery — shared by the event consumer and the
deadline sweep (design › Workflows 1 step 6 / Workflows 2 step 3; the sweep
reuses the **same** rule-evaluation/resolution/commit machinery with the
deterministic synthetic source id ``sweep:<taskId>:<category>:<dueDate>``).

**Commit (step 6):** one DSQL transaction per recipient (the recipient set
is deterministic — sorted by user id — so retries are stable): for each
channel of the rule, the in-app row (``state='unread'``) and/or the
email-channel row (``delivery_state='pending'``, ``recipient_email`` set —
a recipient **without** an email address gets no email row: no send, no
record, not a failure). The DSQL unique key
``(source_event_id, recipient_user_id, channel)`` is the authoritative dedup
(UniqueViolation → skip that row, the commit continues). The
``notification_outbox`` ``NotificationCreateEvent`` rows are written in the
**same** transaction (one per created in-app row — subject = the
notification id). Unresolved-resolution rows commit in their own small
transaction after the recipients.

**Rendering** happens inside the transaction's input preparation (pure
:mod:`notifications.templates` substitution — the stored strings are the
rendered ones; the announcement and the list never re-render).

**Send-email (step 9, after commit):** per email-channel recipient, bounded
in-invocation retries (3 attempts, ~1 s/2 s backoff — injectable sleep)
through the configured :mod:`notifications.transport`; **each attempt
appends** a ``notification_delivery_attempt`` row; the outcome updates the
delivery row + the in-app sibling's ``delivery_state`` + a
``NotificationStateChangeEvent`` outbox row on transition. Exhaustion →
``failed`` + last error, **no further automatic attempts** (recovery = the
audited operations resend).

**Stranded-pending recovery (RC-N2):** an invocation that commits and then
dies before the sends would strand the rows at ``pending`` forever (the
marker ack / unique-key skip never re-sends, and the resend endpoint only
accepts ``failed``). :func:`recover_pending_sends` re-sends a source's rows
still ``pending`` with the same bounded policy — the consumer calls it on
the redelivery paths, the sweep on its checkpoint-skip path.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from aws_lambda_powertools import Metrics
from galaxy_common.db import ConnectionProvider, Executor, transaction
from galaxy_common.events import OutboxRow

from notifications import deps, events, repository, templates
from notifications.resolution import ResolvedRecipient, UnresolvedRecord
from notifications.transport import EmailTransportError

__all__ = [
    "EMAIL_SEND_ATTEMPTS",
    "CreatedNotification",
    "NotificationPlan",
    "build_template_context",
    "commit_plan",
    "commit_plan_single",
    "recover_pending_sends",
    "send_emails",
]

_metrics = Metrics()

#: The bounded in-invocation email attempts (ADR-0028 — 3, ~1 s/2 s backoff).
EMAIL_SEND_ATTEMPTS = 3

#: The backoff schedule between attempts (seconds).
_EMAIL_BACKOFF_S = (1.0, 2.0)


@dataclass(frozen=True)
class NotificationPlan:
    """One rule's notification production for one source (event or sweep
    task) — everything the commit needs, resolved up front."""

    rule: dict[str, Any]
    source_event_id: str
    correlation_id: str
    recipients: Sequence[ResolvedRecipient]
    unresolved: Sequence[UnresolvedRecord] = field(default_factory=list)
    order_id: str | None = None
    project_id: str | None = None
    task: dict[str, Any] | None = None  # {id, title, due_date, customer_project_id}
    event_type: str | None = None
    event_state: str | None = None
    event_time: str | None = None


@dataclass(frozen=True)
class CreatedNotification:
    """One recipient's committed output (for the announce/email steps)."""

    recipient: ResolvedRecipient
    in_app_row: dict[str, Any] | None  # None when the rule has no in-app channel
    email_row_id: str | None  # the email-channel row id (the delivery record)
    email_subject: str
    email_body: str
    correlation_id: str
    outbox_rows: list[OutboxRow] = field(default_factory=list)


def build_template_context(
    plan: NotificationPlan, recipient: ResolvedRecipient
) -> dict[str, str]:
    """The fixed context map for one recipient (design › Templates — the
    pinned token table: ``order.id``, ``order.state``, ``project.id``,
    ``project.name``, ``task.id``, ``task.title``, ``task.dueDate``,
    ``event.type``, ``event.time``, ``correlation.id``, ``recipient.name``,
    ``category.label``, ``severity.label``)."""
    task = plan.task or {}
    due_date = task.get("due_date")
    return {
        "order.id": plan.order_id or "",
        "order.state": plan.event_state or "",
        "project.id": plan.project_id or "",
        "project.name": str(task.get("project_name", "") or ""),
        "task.id": str(task.get("id", "") or ""),
        "task.title": str(task.get("title", "") or ""),
        "task.dueDate": due_date.isoformat() if isinstance(due_date, date) else "",
        "event.type": plan.event_type or "",
        "event.time": plan.event_time or "",
        "correlation.id": plan.correlation_id,
        "recipient.name": recipient.name,
        "category.label": templates.CATEGORY_LABELS.get(
            str(plan.rule.get("category", "")), ""
        ),
        "severity.label": templates.SEVERITY_LABELS.get(
            str(plan.rule.get("severity", "")), ""
        ),
    }


def _render_row(
    plan: NotificationPlan,
    recipient: ResolvedRecipient,
    channel: str,
) -> tuple[str, str]:
    """The rendered (title, body) for one channel — pure substitution from
    the fixed context map (stored rendered; the announcement and the list
    never re-render)."""
    context = build_template_context(plan, recipient)
    rule = plan.rule
    if channel == "email":
        return (
            templates.render(rule["email_subject_template"], context),
            templates.render(rule["email_body_template"], context),
        )
    return (
        templates.render(rule["in_app_title_template"], context),
        templates.render(rule["in_app_body_template"], context),
    )


@dataclass
class _CommitOutcome:
    in_app_row: dict[str, Any] | None = None
    email_row_id: str | None = None
    email_subject: str = ""
    email_body: str = ""
    outbox_rows: list[OutboxRow] = field(default_factory=list)


def commit_plan(
    plan: NotificationPlan, *, provider: ConnectionProvider | None = None
) -> list[CreatedNotification]:
    """Commit one plan: one DSQL transaction per recipient (deterministic
    order — sorted by user id), then the unresolved rows. Returns the
    created notifications (in-app row + email row id + outbox rows) for the
    post-commit steps."""
    created: list[CreatedNotification] = []
    for recipient in sorted(plan.recipients, key=lambda item: item.user_id):
        outcome = _commit_one(plan, recipient, provider=provider)
        created.append(
            CreatedNotification(
                recipient=recipient,
                in_app_row=outcome.in_app_row,
                email_row_id=outcome.email_row_id,
                email_subject=outcome.email_subject,
                email_body=outcome.email_body,
                correlation_id=plan.correlation_id,
                outbox_rows=outcome.outbox_rows,
            )
        )

    # The unresolved rows commit in their own small transaction (they are
    # per-specifier, not per-recipient).
    if plan.unresolved:

        def work_unresolved(conn: Executor) -> None:
            for record in plan.unresolved:
                repository.insert_unresolved(
                    conn,
                    {
                        "rule_id": plan.rule["id"],
                        "rule_name": plan.rule.get("name"),
                        "category": plan.rule["category"],
                        "source_ref": plan.source_event_id,
                        "specifier_kind": record.specifier_kind,
                        "specifier_value": record.specifier_value,
                        "detail": record.detail,
                    },
                )

        transaction(work_unresolved, provider=provider)

    return created


def commit_plan_single(
    plan: NotificationPlan,
    *,
    inside_tx: Callable[[Executor], None] | None = None,
    provider: ConnectionProvider | None = None,
) -> list[CreatedNotification]:
    """The sweep variant (ADR-0027): the WHOLE plan — every recipient's rows,
    the unresolved rows and the ``inside_tx`` hook (the checkpoint row) —
    commits in **one** transaction per task. Restarts never re-notify: the
    checkpoint and the notifications are atomic.

    ``inside_tx`` runs inside the transaction (the sweep passes the
    checkpoint insert); a ``UniqueViolation`` on the checkpoint (a concurrent
    run) skips the checkpoint row only — the notifications were committed by
    the unique key's skip-row semantics anyway.
    """
    created: list[CreatedNotification] = []

    def work(conn: Executor) -> list[CreatedNotification]:
        outcomes: list[CreatedNotification] = []
        for recipient in sorted(plan.recipients, key=lambda item: item.user_id):
            outcome = _commit_one_conn(conn, plan, recipient)
            outcomes.append(
                CreatedNotification(
                    recipient=recipient,
                    in_app_row=outcome.in_app_row,
                    email_row_id=outcome.email_row_id,
                    email_subject=outcome.email_subject,
                    email_body=outcome.email_body,
                    correlation_id=plan.correlation_id,
                    outbox_rows=outcome.outbox_rows,
                )
            )
        if plan.unresolved:
            for record in plan.unresolved:
                repository.insert_unresolved(
                    conn,
                    {
                        "rule_id": plan.rule["id"],
                        "rule_name": plan.rule.get("name"),
                        "category": plan.rule["category"],
                        "source_ref": plan.source_event_id,
                        "specifier_kind": record.specifier_kind,
                        "specifier_value": record.specifier_value,
                        "detail": record.detail,
                    },
                )
        if inside_tx is not None:
            inside_tx(conn)
        return outcomes

    result = transaction(work, provider=provider)
    assert isinstance(result, list)
    created.extend(result)
    return created


def _commit_one_conn(
    conn: Executor, plan: NotificationPlan, recipient: ResolvedRecipient
) -> _CommitOutcome:
    """One recipient's rows + outbox rows on an OPEN connection (no
    transaction of its own — the caller owns the transaction boundary)."""
    outcome = _CommitOutcome()
    channels = plan.rule.get("channels") or []
    for channel in channels:
        if channel == "email" and recipient.email is None:
            # A recipient without an email address: no send, no record,
            # not a failure (design › Workflows 1 step 9).
            continue
        title, body = _render_row(plan, recipient, str(channel))
        row: dict[str, Any] = {
            "recipient_user_id": recipient.user_id,
            "channel": channel,
            "category": plan.rule["category"],
            "severity": plan.rule["severity"],
            "title": title,
            "body": body,
            "rule_id": plan.rule["id"],
            "rule_name": plan.rule.get("name"),
            "order_id": plan.order_id,
            "project_id": plan.project_id,
            "task_id": (plan.task or {}).get("id"),
            "task_title": (plan.task or {}).get("title"),
            "task_due_date": (plan.task or {}).get("due_date"),
            "source_event_id": plan.source_event_id,
            "correlation_id": plan.correlation_id,
            "recipient_email": recipient.email if channel == "email" else None,
            "state": "unread",
            "delivery_state": "pending" if channel == "email" else None,
            "delivery_last_error": None,
            "delivery_updated_at": None,
        }
        notification_id = repository.insert_notification(conn, row)
        if notification_id is None:
            _metrics.add_metric("NotificationsDedupSkipped", "Count", 1)
            continue
        row["id"] = notification_id
        if channel == "in-app":
            outcome.in_app_row = row
            outcome.outbox_rows.append(
                events.write_create_event(conn, row, correlation_id=plan.correlation_id)
            )
        else:
            outcome.email_row_id = notification_id
            outcome.email_subject = title
            outcome.email_body = body
    return outcome


def _commit_one(
    plan: NotificationPlan,
    recipient: ResolvedRecipient,
    *,
    provider: ConnectionProvider | None,
) -> _CommitOutcome:
    """One recipient's transaction: the channel rows + the create-event
    outbox rows (atomic)."""

    def work(conn: Executor) -> _CommitOutcome:
        return _commit_one_conn(conn, plan, recipient)

    result = transaction(work, provider=provider)
    assert isinstance(result, _CommitOutcome)
    return result


def send_emails(
    created: Sequence[CreatedNotification],
    *,
    provider: ConnectionProvider | None = None,
    sleep: Callable[[float], None] | None = None,
    transport: Any | None = None,
) -> list[OutboxRow]:
    """Step 9 — the post-commit email sends with bounded in-invocation
    retries. Returns the state-change outbox rows written on transitions
    (for the post-commit publish tail).

    Per email recipient: up to 3 attempts (~1 s/2 s backoff); **each attempt
    appends** a ``notification_delivery_attempt`` row; the outcome updates
    the delivery row + the in-app sibling + a ``NotificationStateChangeEvent``
    outbox row on transition. Exhaustion → ``failed`` + last error, no
    further automatic attempts.
    """
    sleeper = sleep if sleep is not None else time.sleep
    active_transport = transport
    outbox_rows: list[OutboxRow] = []
    for item in created:
        if item.email_row_id is None:
            continue  # no email channel or no email address — no send, no record
        recipient = item.recipient
        if (
            recipient.email is None
        ):  # pragma: no cover — the email row exists only with an email
            continue
        if active_transport is None:
            # Resolve lazily: an in-app-only batch never touches the email
            # transport (the sweep Lambda carries no email-transport env —
            # design › Configuration).
            active_transport = deps.get_transport()
        outbox_rows.extend(
            _send_with_retries(
                item.email_row_id,
                recipient.email,
                item.email_subject,
                item.email_body,
                item.correlation_id,
                start_no=1,
                provider=provider,
                sleep=sleeper,
                transport=active_transport,
            )
        )
    return outbox_rows


def recover_pending_sends(
    source_event_id: str,
    *,
    provider: ConnectionProvider | None = None,
    sleep: Callable[[float], None] | None = None,
    transport: Any | None = None,
) -> list[OutboxRow]:
    """RC-N2 recovery — re-send the email rows a previous invocation
    committed but never sent.

    The crash window: an invocation commits the rows (step 6), then dies
    before/during the sends (step 9 — a Lambda timeout mid-batch, a
    deploy/kill). On redelivery the marker ack (marker present) or the
    unique-key skip (marker absent) would otherwise strand the rows at
    ``pending`` **forever** — the resend endpoint only accepts ``failed``.
    This picks up the source's rows still ``pending`` and runs the SAME
    bounded send policy for them (attempt numbering continues the delivery's
    history). A recovered send that exhausts goes ``failed`` — the audited
    operations resend then owns recovery (never retried forever). Rows
    already ``sent``/``failed`` are never touched. Returns the state-change
    outbox rows written on transitions.
    """
    active_transport = transport if transport is not None else deps.get_transport()
    sleeper = sleep if sleep is not None else time.sleep

    def load(conn: Executor) -> list[dict[str, Any]]:
        return repository.list_pending_email_rows(conn, source_event_id)

    pending = transaction(load, provider=provider)
    deliverable = [row for row in pending if row.get("recipient_email")]
    if not deliverable:
        return []

    delivery_ids = [str(row["id"]) for row in deliverable]

    def load_attempt_counts(
        conn: Executor, delivery_ids: list[str] = delivery_ids
    ) -> dict[str, list[dict[str, Any]]]:
        return repository.list_attempts_for_deliveries(conn, delivery_ids)

    # One batched query for all pending deliveries' attempt histories
    # (instead of one point-query transaction per row).
    attempts_by_delivery = transaction(load_attempt_counts, provider=provider)

    outbox_rows: list[OutboxRow] = []
    for row in deliverable:
        delivery_id = str(row["id"])
        to = str(row["recipient_email"])
        existing = len(attempts_by_delivery.get(delivery_id, []))
        outbox_rows.extend(
            _send_with_retries(
                delivery_id,
                to,
                str(row["title"]),
                str(row["body"]),
                str(row["correlation_id"]),
                start_no=existing + 1,
                provider=provider,
                sleep=sleeper,
                transport=active_transport,
            )
        )
        _metrics.add_metric("EmailDeliveryRecovered", "Count", 1)
    return outbox_rows


def _send_with_retries(
    delivery_id: str,
    to: str,
    subject: str,
    body: str,
    correlation_id: str,
    *,
    start_no: int,
    provider: ConnectionProvider | None,
    sleep: Callable[[float], None],
    transport: Any,
) -> list[OutboxRow]:
    """The bounded send loop shared by the post-commit sends (step 9) and
    the RC-N2 stranded-pending recovery: up to ``EMAIL_SEND_ATTEMPTS``
    attempts (~1 s/2 s backoff), **each appending** a
    ``notification_delivery_attempt`` row (numbered from ``start_no``); the
    outcome updates the delivery row + the in-app sibling mirror + a
    ``NotificationStateChangeEvent`` outbox row on transition. Exhaustion →
    ``failed`` + last error, no further automatic attempts."""
    last_error: str | None = None
    status = "failed"
    for offset in range(EMAIL_SEND_ATTEMPTS):
        attempt_no = start_no + offset
        try:
            transport.send(
                to=to,
                from_address="",
                subject=subject,
                body=body,
                correlation_id=correlation_id,
            )
            status = "sent"
            last_error = None
        except Exception as exc:  # noqa: BLE001 — a transport failure is
            # an outcome, never fatal (the in-app row is committed).
            status = "failed"
            last_error = _safe_error_reason(exc)
        # Each attempt appends its row (its own small transaction).
        _record_attempt(
            delivery_id,
            attempt_no,
            status,
            last_error,
            provider=provider,
        )
        _metrics.add_metric("EmailDeliveryAttempts", "Count", 1)
        if status == "sent":
            break
        if offset < EMAIL_SEND_ATTEMPTS - 1:
            sleep(_EMAIL_BACKOFF_S[offset])
    if status == "failed":
        _metrics.add_metric("EmailDeliveryFailed", "Count", 1)
    return _record_outcome(
        delivery_id, status, last_error, correlation_id, provider=provider
    )


def _record_attempt(
    delivery_id: str,
    attempt_no: int,
    status: str,
    last_error: str | None,
    *,
    provider: ConnectionProvider | None,
) -> None:
    def work(conn: Executor) -> None:
        repository.insert_delivery_attempt(
            conn,
            delivery_id,
            attempt_no,
            "auto",
            status,
            error_reason=last_error,
        )

    transaction(work, provider=provider)


def _record_outcome(
    delivery_id: str,
    status: str,
    last_error: str | None,
    correlation_id: str,
    *,
    provider: ConnectionProvider | None,
) -> list[OutboxRow]:
    """The outcome transaction: the delivery row + the in-app sibling mirror
    + the ``NotificationStateChangeEvent`` outbox row on transition."""
    written: list[OutboxRow] = []

    def work(conn: Executor) -> None:
        transitioned = repository.update_delivery_outcome(
            conn, delivery_id, status, last_error=last_error
        )
        if transitioned:
            written.append(
                events.write_state_change(
                    conn,
                    delivery_id,
                    {"deliveryState": status, "lastError": last_error},
                    correlation_id=correlation_id,
                )
            )

    transaction(work, provider=provider)
    return written


def _safe_error_reason(exc: BaseException) -> str:
    """A safe error reason for the attempt row / delivery record — the
    exception's own message when it is an :class:`EmailTransportError`
    (built to carry only type + status, never the body); the exception type
    otherwise. Never the email body, never a secret."""
    if isinstance(exc, EmailTransportError):
        return exc.reason[:500]
    return type(exc).__name__
