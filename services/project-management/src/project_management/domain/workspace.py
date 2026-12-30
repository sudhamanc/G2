"""``domain.workspace`` — task ownership actions, the overdue derivation and
the my-follow-ups aggregation (add-pm-assignment-and-checklists, task 4.5;
design D4/D8/D9).

- **Task owner defaults**: task creation reads the project's current
  ``owner_user_id`` **in the creation transaction**; an unassigned project
  yields an owner-less task (excluded from everyone's follow-ups).
- **One owner-change service** (``change_task_owner``) used by **both** the
  delivered PATCH-owner path and the new commands — every owner change is
  recorded (``project_task_action``) and evented
  (``ProjectTaskAssignmentChangeEvent``) on both paths.
- **recall / bypass / transfer** write the append-only ``project_task_action``
  log (actor + timestamp; the bypass reason is mandatory) + the delivered
  ``transitions`` entry. Recall publishes **exactly one**
  ``ProjectTaskAssignmentChangeEvent`` (owner null + status open + action
  ``recalled``) **and exactly one** delivered ``ProjectTaskStateChangeEvent``
  (status ``open``) in the same transaction (D-RECALL-EVENTS, superseding the
  earlier single-event default m-1529); bypass is a pure state change riding
  exactly one delivered ``ProjectTaskStateChangeEvent`` (status ``bypassed``)
  with no assignment event; transfer publishes an assignment event
  (``transferred``).
- **Overdue** is derived at query time (no sweeper, no materialization — D8):
  ``due_date < now`` and status not in ``{completed, bypassed}`` (the spec's
  ``cancelled`` term is a reserved exclusion), scoped per role (PM → owned,
  PGM → supervised union, admin / internal-read-only → all).
- **My follow-ups** is one computed read scoped to the caller (D9): owned
  projects and open/in-progress tasks (incl. ad hoc) only — checklist items
  are excluded (D-FOLLOWUPS-CHECKLISTS / m-2970) — with overdue flags computed
  at read time.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from galaxy_common import db
from galaxy_common.db import (
    ConnectionProvider,
    Executor,
    _rows_of,
    count_from,
    select_from,
)
from galaxy_common.directory import supervised_pm_ids as directory_supervised_pm_ids
from galaxy_common.events import OutboxRow
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from project_management import domain, events, repository
from project_management.domain import assignment as assignment_domain

__all__ = [
    "bypass_task",
    "change_task_owner",
    "default_task_owner",
    "get_my_follow_ups",
    "list_overdue_tasks",
    "recall_task",
    "transfer_task",
]

#: The task statuses a recall / bypass may act on (open | inProgress); a final
#: state (completed | bypassed) is 409 ``TaskFinalState``.
_ACTIONABLE_STATUSES = ["open", "inProgress"]
#: The statuses a transfer may act on (open | inProgress | completed — a
#: completed task may still be reassigned; bypassed is terminal).
_TRANSFERABLE_STATUSES = ["open", "inProgress", "completed"]
#: The overdue exclusion: a task is overdue when not completed / bypassed
#: (the spec's ``cancelled`` term is a reserved exclusion — no such state).
_OVERDUE_STATUSES = ["open", "inProgress"]
#: The open statuses for the follow-ups task panel.
_OPEN_STATUSES = ["open", "inProgress"]

_TASK_ACTION_INSERT = (
    "INSERT INTO project_task_action "
    "(id, project_task_id, action, actor_user_id, reason, previous_owner, "
    "new_owner, acted_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
)

_RECALL_UPDATE = (
    "UPDATE project_task SET owner = %s, status = %s, transitions = %s, "
    "updated_at = now() WHERE id = %s AND status = ANY(%s)"
)
_BYPASS_UPDATE = (
    "UPDATE project_task SET status = %s, transitions = %s, updated_at = now() "
    "WHERE id = %s AND status = ANY(%s)"
)
_TRANSFER_UPDATE = (
    "UPDATE project_task SET owner = %s, transitions = %s, updated_at = now() "
    "WHERE id = %s AND status = ANY(%s)"
)

_SELECT_PROJECT_IDS_OWNED = (
    "SELECT id FROM project_customer_project WHERE owner_user_id = ANY(%s)"
)
_SELECT_PROJECT_CUSTOMER = (
    "SELECT id, customer_external_id FROM project_customer_project WHERE id = ANY(%s)"
)
_SELECT_OWNED_PROJECTS = (
    "SELECT id, customer_external_id, name, description, state, source, created_at, "
    "updated_at, owner_user_id, execution_readiness FROM project_customer_project "
    "WHERE owner_user_id = %s ORDER BY created_at ASC"
)
_SELECT_OPEN_TASKS = (
    "SELECT id, customer_project_id, site_id, title, description, owner, status, "
    "due_date, transitions, created_by, created_at, updated_at FROM project_task "
    "WHERE owner = %s AND status = ANY(%s) ORDER BY due_date ASC"
)

_TASK_COLUMNS = repository._TASK_COLUMNS


# --------------------------------------------------------------------------
# Error helpers
# --------------------------------------------------------------------------


def _task_final_state(message: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT, reason="TaskFinalState", message=message
    )


def _bypass_reason_required() -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="BypassReasonRequired",
        message="A bypass requires a non-empty reason",
    )


def _invalid_target(message: str) -> TmfApiError:
    return TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidTarget", message=message)


def _rowcount_of(result: Any) -> int:
    rowcount = getattr(result, "rowcount", None)
    return rowcount if isinstance(rowcount, int) else 0


def _row_to_dict(columns: Sequence[str], row: Sequence[Any]) -> dict[str, Any]:
    return dict(zip(columns, row, strict=True))


# --------------------------------------------------------------------------
# Task owner defaults + the owner-change service (4.5)
# --------------------------------------------------------------------------


def default_task_owner(conn: Executor, project_id: str) -> str | None:
    """The project's current ``owner_user_id`` — read **in the creation
    transaction** by task creation. An unassigned project yields ``None`` (an
    owner-less task, excluded from everyone's follow-ups)."""
    project = repository.get_project_by_id(conn, project_id)
    if project is None:
        raise domain.not_found("customer project", project_id)
    owner = project.get("owner_user_id")
    return str(owner) if owner is not None else None


def _insert_task_action(
    conn: Executor,
    *,
    task_id: str,
    action: str,
    actor: str,
    reason: str | None,
    previous_owner: str | None,
    new_owner: str | None,
    now: datetime,
) -> None:
    conn.execute(
        _TASK_ACTION_INSERT,
        (
            str(uuid.uuid4()),
            task_id,
            action,
            actor,
            reason,
            previous_owner,
            new_owner,
            now,
        ),
    )


def change_task_owner(
    conn: Executor,
    *,
    task: dict[str, Any],
    new_owner: str | None,
    actor: str,
    event_action: str,
    reason: str | None = None,
    now: datetime | None = None,
    order_id: str | None = None,
) -> OutboxRow:
    """The **one** owner-change service (D4): records the append-only action row
    (``project_task_action.action`` — the ``transfer`` vocabulary for an owner
    change) and publishes exactly one ``ProjectTaskAssignmentChangeEvent`` (the
    event ``action`` vocabulary — ``transferred`` / ``reassigned``). Used by the
    delivered PATCH-owner path **and** the new commands, so "every owner change
    is recorded and evented" holds on both paths. The caller has already applied
    the task mutation in this transaction."""
    now = now if now is not None else datetime.now(UTC)
    task_id = str(task["id"])
    _insert_task_action(
        conn,
        task_id=task_id,
        action="transfer",
        actor=actor,
        reason=reason,
        previous_owner=task.get("owner"),
        new_owner=new_owner,
        now=now,
    )
    return events.write_task_assignment_change_event(
        conn,
        task_id=task_id,
        project_id=str(task["customer_project_id"]),
        action=event_action,
        previous_owner_user_id=task.get("owner"),
        owner_user_id=new_owner,
        status=None,
        actor_user_id=actor,
        changed_at=now,
        order_id=order_id,
    )


# --------------------------------------------------------------------------
# recall / bypass / transfer (4.5)
# --------------------------------------------------------------------------


def _load_task_and_project(
    conn: Executor, task_id: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    task = repository.get_task_by_id(conn, task_id)
    if task is None:
        raise domain.not_found("project task", task_id)
    project = repository.get_project_by_id(conn, str(task["customer_project_id"]))
    if project is None:  # pragma: no cover — the task references it
        raise domain.not_found("customer project", str(task["customer_project_id"]))
    return task, project


def recall_task(
    provider: ConnectionProvider | None, *, task_id: str, actor: str
) -> tuple[dict[str, Any], list[OutboxRow]]:
    """Recall an open/in-progress task to the project's open pool (owner null,
    status open). A final state is 409 ``TaskFinalState``. Publishes exactly one
    ``ProjectTaskAssignmentChangeEvent`` (owner null + status open + action
    ``recalled``) **and** exactly one delivered ``ProjectTaskStateChangeEvent``
    (status ``open``), both written to the outbox in the same transaction
    (D-RECALL-EVENTS, superseding m-1529)."""

    def work(conn: Executor) -> tuple[dict[str, Any], list[OutboxRow]]:
        task, project = _load_task_and_project(conn, task_id)
        assignment_domain.ensure_project_open(project)
        now = datetime.now(UTC)
        previous_owner = task.get("owner")
        transitions = json.dumps(
            list(task.get("transitions") or [])
            + [
                domain.transition_entry(
                    from_status=str(task["status"]),
                    to_status="open",
                    at=now,
                    by=actor,
                )
            ]
        )
        rowcount = _rowcount_of(
            conn.execute(
                _RECALL_UPDATE,
                (None, "open", transitions, task_id, _ACTIONABLE_STATUSES),
            )
        )
        if rowcount == 0:
            raise _task_final_state(
                f"Task {task_id} is {task['status']} and cannot be recalled"
            )
        _insert_task_action(
            conn,
            task_id=task_id,
            action="recall",
            actor=actor,
            reason=None,
            previous_owner=previous_owner,
            new_owner=None,
            now=now,
        )
        assignment_outbox = events.write_task_assignment_change_event(
            conn,
            task_id=task_id,
            project_id=str(task["customer_project_id"]),
            action="recalled",
            previous_owner_user_id=previous_owner,
            owner_user_id=None,
            status="open",
            actor_user_id=actor,
            changed_at=now,
        )
        # D-RECALL-EVENTS: the delivered state event rides the same transaction
        # (exactly one of each event type).
        state_outbox = events.write_task_state_change_event(
            conn, row={"id": task_id, "status": "open"}
        )
        updated = repository.get_task_by_id(conn, task_id)
        assert updated is not None  # pragma: no cover
        return updated, [assignment_outbox, state_outbox]

    return db.transaction(work, provider=provider)


def bypass_task(
    provider: ConnectionProvider | None, *, task_id: str, actor: str, reason: str
) -> tuple[dict[str, Any], list[OutboxRow]]:
    """Bypass an open/in-progress task with a **mandatory** reason (400
    ``BypassReasonRequired`` before the transaction). A bypassed task leaves
    open/overdue counts and is never deleted. It publishes exactly one
    delivered ``ProjectTaskStateChangeEvent`` (status ``bypassed``) and no
    assignment event (D-RECALL-EVENTS)."""
    if not reason or not reason.strip():
        raise _bypass_reason_required()

    def work(conn: Executor) -> tuple[dict[str, Any], list[OutboxRow]]:
        task, project = _load_task_and_project(conn, task_id)
        assignment_domain.ensure_project_open(project)
        now = datetime.now(UTC)
        transitions = json.dumps(
            list(task.get("transitions") or [])
            + [
                domain.transition_entry(
                    from_status=str(task["status"]),
                    to_status="bypassed",
                    at=now,
                    by=actor,
                )
            ]
        )
        rowcount = _rowcount_of(
            conn.execute(
                _BYPASS_UPDATE,
                ("bypassed", transitions, task_id, _ACTIONABLE_STATUSES),
            )
        )
        if rowcount == 0:
            raise _task_final_state(
                f"Task {task_id} is {task['status']} and cannot be bypassed"
            )
        _insert_task_action(
            conn,
            task_id=task_id,
            action="bypass",
            actor=actor,
            reason=reason,
            previous_owner=task.get("owner"),
            new_owner=task.get("owner"),
            now=now,
        )
        # Bypass is a pure state change — the delivered state event (D4).
        outbox = events.write_task_state_change_event(
            conn, row={"id": task_id, "status": "bypassed"}
        )
        updated = repository.get_task_by_id(conn, task_id)
        assert updated is not None  # pragma: no cover
        return updated, [outbox]

    return db.transaction(work, provider=provider)


def transfer_task(
    provider: ConnectionProvider | None,
    *,
    task_id: str,
    target_owner: str,
    actor: str,
) -> tuple[dict[str, Any], list[OutboxRow]]:
    """Transfer a task to another user (the target must be an **active user** —
    validated by the handler via the directory helper, 400 ``InvalidTarget``
    otherwise). Records the action + publishes one assignment event
    (``transferred``)."""

    def work(conn: Executor) -> tuple[dict[str, Any], list[OutboxRow]]:
        task, project = _load_task_and_project(conn, task_id)
        assignment_domain.ensure_project_open(project)
        now = datetime.now(UTC)
        transitions = json.dumps(
            list(task.get("transitions") or [])
            + [
                domain.transition_entry(
                    from_status=str(task["status"]),
                    to_status=str(task["status"]),
                    at=now,
                    by=actor,
                )
            ]
        )
        rowcount = _rowcount_of(
            conn.execute(
                _TRANSFER_UPDATE,
                (target_owner, transitions, task_id, _TRANSFERABLE_STATUSES),
            )
        )
        if rowcount == 0:
            raise _task_final_state(
                f"Task {task_id} is {task['status']} and cannot be transferred"
            )
        outbox = change_task_owner(
            conn,
            task=task,
            new_owner=target_owner,
            actor=actor,
            event_action="transferred",
            now=now,
        )
        updated = repository.get_task_by_id(conn, task_id)
        assert updated is not None  # pragma: no cover
        return updated, [outbox]

    return db.transaction(work, provider=provider)


# --------------------------------------------------------------------------
# Overdue derivation (D8 — query-time, per-role scoping)
# --------------------------------------------------------------------------


def _visible_project_ids(
    provider: ConnectionProvider | None,
    *,
    caller_sub: str,
    roles: Sequence[str],
    supervised_pm_ids: Sequence[str] | None = None,
) -> list[str] | None:
    """The project ids the caller's role may see overdue tasks for. ``None``
    means **all** (admin / internal-read-only).

    ``supervised_pm_ids`` lets the handler pass the supervision list already
    resolved for authorization (one directory read per request); direct
    callers fall back to the directory helper."""
    role_set = set(roles)
    if "admin" in role_set or "internalReadOnly" in role_set:
        return None
    if "programManager" in role_set:
        supervised = (
            supervised_pm_ids
            if supervised_pm_ids is not None
            else directory_supervised_pm_ids(caller_sub, provider=provider)
        )
        owners = [caller_sub, *supervised]
    elif "customerProjectManager" in role_set:
        owners = [caller_sub]
    else:
        return []

    def work(conn: Executor) -> list[str]:
        rows = _rows_of(conn.execute(_SELECT_PROJECT_IDS_OWNED, (owners,)))
        return [str(row[0]) for row in rows]

    return db.transaction(work, provider=provider)


def _days_past_due(due_date: Any, now: datetime) -> int:
    if not isinstance(due_date, datetime):
        return 0
    delta = now - due_date
    return max(0, delta.days)


def _is_overdue(due_date: Any, now: datetime) -> bool:
    """The shared overdue predicate (D8/D9): a task is overdue when its due
    date is strictly before ``now`` — the same ``due_date < %s`` predicate the
    /overdueTask query uses, regardless of elapsed whole days."""
    return isinstance(due_date, datetime) and due_date < now


def list_overdue_tasks(
    provider: ConnectionProvider | None,
    *,
    caller_sub: str,
    roles: Sequence[str],
    customer_project_id: str | None = None,
    offset: int = 0,
    limit: int = 100,
    supervised_pm_ids: Sequence[str] | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """The overdue tasks derived at query time, scoped to the caller's role.
    Each entry carries the task, its project, its owner, its due date and
    ``daysPastDue`` (computed at read time).

    ``customer_project_id`` (the contract ``customerProjectId`` filter) composes
    with the role scope: a PM/PGM filtering a project outside its visible
    project scope is refused 403 (the collection row-filter convention);
    admins and the read-only role may filter any project. The count and the
    page are both executed in SQL (``COUNT(*)`` plus ``LIMIT``/``OFFSET``)."""
    visible = _visible_project_ids(
        provider,
        caller_sub=caller_sub,
        roles=roles,
        supervised_pm_ids=supervised_pm_ids,
    )
    if (
        customer_project_id is not None
        and visible is not None
        and customer_project_id not in visible
    ):
        raise domain.forbidden()
    now = datetime.now(UTC)
    fragments = ["due_date < %s", "status = ANY(%s)"]
    params: list[Any] = [now, list(_OVERDUE_STATUSES)]
    if customer_project_id is not None:
        fragments.append("customer_project_id = %s")
        params.append(customer_project_id)
    if visible is not None:
        if not visible:
            return 0, []
        fragments.append("customer_project_id = ANY(%s)")
        params.append(list(visible))
    where = tuple(fragments)
    count_sql = count_from("project_task", where=where)
    page_sql = select_from(
        _TASK_COLUMNS,
        "project_task",
        where=where,
        order_by=("due_date ASC",),
        limit_offset=True,
    )

    def work(conn: Executor) -> tuple[int, list[dict[str, Any]]]:
        count_rows = _rows_of(conn.execute(count_sql, tuple(params)))
        total = int(count_rows[0][0]) if count_rows else 0
        rows = _rows_of(conn.execute(page_sql, (*params, limit, offset)))
        tasks = [_row_to_dict(_TASK_COLUMNS, row) for row in rows]
        # The project customer references for the page entries (one batched read).
        project_ids = sorted({str(t["customer_project_id"]) for t in tasks})
        customer_by_project: dict[str, str] = {}
        if project_ids:
            proj_rows = _rows_of(conn.execute(_SELECT_PROJECT_CUSTOMER, (project_ids,)))
            for proj_row in proj_rows:
                customer_by_project[str(proj_row[0])] = str(proj_row[1])
        entries = [
            {
                "id": str(t["id"]),
                "title": t["title"],
                "status": t["status"],
                "owner": t.get("owner"),
                "customerProjectId": str(t["customer_project_id"]),
                "customerExternalId": customer_by_project.get(
                    str(t["customer_project_id"])
                ),
                "dueDate": t.get("due_date"),
                "daysPastDue": _days_past_due(t.get("due_date"), now),
            }
            for t in tasks
        ]
        return total, entries

    return db.transaction(work, provider=provider)


# --------------------------------------------------------------------------
# My follow-ups (D9 — caller-scoped aggregate)
# --------------------------------------------------------------------------


def get_my_follow_ups(
    provider: ConnectionProvider | None, *, caller_sub: str
) -> dict[str, list[dict[str, Any]]]:
    """Everything the signed-in caller must act on: the projects they own and
    the tasks assigned to them that are open/in-progress (incl. ad hoc).
    Checklist items are excluded from everyone's follow-ups
    (D-FOLLOWUPS-CHECKLISTS / m-2970). Overdue flags computed at read time.
    Unpaged (per-user cardinality is small — documented deviation)."""
    now = datetime.now(UTC)

    def work(conn: Executor) -> dict[str, list[dict[str, Any]]]:
        project_rows = _rows_of(conn.execute(_SELECT_OWNED_PROJECTS, (caller_sub,)))
        # Column order: id, customer_external_id, name, description, state,
        # source, created_at, updated_at, owner_user_id, execution_readiness.
        projects = [
            {
                "id": str(row[0]),
                "name": row[2],
                "customerExternalId": row[1],
                "state": row[4],
                "executionReadiness": row[9] or "pending",
            }
            for row in project_rows
        ]

        task_rows = _rows_of(
            conn.execute(_SELECT_OPEN_TASKS, (caller_sub, _OPEN_STATUSES))
        )
        tasks = [
            {
                "id": str(row[0]),
                "title": row[3],
                "customerProjectId": str(row[1]),
                "status": row[6],
                "dueDate": row[7],
                "overdue": _is_overdue(row[7], now),
            }
            for row in task_rows
        ]

        return {"projects": projects, "tasks": tasks}

    return db.transaction(work, provider=provider)
