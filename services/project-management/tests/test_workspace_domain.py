"""Unit tests for ``project_management.domain.workspace`` (task 4.5).

Task owner defaults, the recall/bypass/transfer actions (action row + event +
transitions), the closed-project guard on every mutation shape, the per-role
overdue scoping matrix and the caller-scoped follow-ups aggregate.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fakedb import FakeDSQL, FakeDSQLProvider
from galaxy_common.tmf import TmfApiError

from project_management import deps
from project_management.domain import workspace

NOW = datetime(2026, 12, 14, 9, 0, 0, tzinfo=UTC)
# Relative to the real clock (the domain derives overdue against now()): a date
# safely in the past and one safely in the future, so the tests are deterministic.
PAST_DUE = datetime.now(UTC) - timedelta(days=5)
FUTURE_DUE = datetime.now(UTC) + timedelta(days=30)


def _project(
    project_id: str = "proj-1",
    *,
    customer: str = "c-1",
    owner: str | None = "pm-1",
    state: str = "active",
) -> dict[str, Any]:
    return {
        "id": project_id,
        "customer_external_id": customer,
        "name": "Acme",
        "description": None,
        "state": state,
        "source": "orderFeed",
        "created_at": NOW,
        "updated_at": NOW,
        "owner_user_id": owner,
        "execution_readiness": "pending",
    }


def _task(
    task_id: str = "t-1",
    *,
    project_id: str = "proj-1",
    owner: str | None = "pm-1",
    status: str = "open",
    due_date: datetime | None = None,
) -> dict[str, Any]:
    return {
        "id": task_id,
        "customer_project_id": project_id,
        "site_id": None,
        "title": "Confirm access",
        "description": None,
        "owner": owner,
        "status": status,
        "due_date": due_date,
        "transitions": [],
        "created_by": "pm-1",
        "created_at": NOW,
        "updated_at": NOW,
    }


@pytest.fixture
def conn() -> FakeDSQL:
    connection = FakeDSQL()
    deps.set_provider(FakeDSQLProvider(connection))
    return connection


@pytest.fixture
def provider(conn: FakeDSQL) -> Any:
    return deps.get_provider()


# --------------------------------------------------------------------------
# Task owner defaults
# --------------------------------------------------------------------------


def test_default_task_owner_reads_the_project_owner(conn: FakeDSQL) -> None:
    conn.seed("project_customer_project", [_project("proj-1", owner="pm-1")])
    assert workspace.default_task_owner(conn, "proj-1") == "pm-1"


def test_default_task_owner_unassigned_project_is_ownerless(conn: FakeDSQL) -> None:
    conn.seed("project_customer_project", [_project("proj-1", owner=None)])
    assert workspace.default_task_owner(conn, "proj-1") is None


# --------------------------------------------------------------------------
# recall
# --------------------------------------------------------------------------


def test_recall_returns_task_to_open_pool_with_one_event(
    conn: FakeDSQL, provider: Any
) -> None:
    conn.seed("project_customer_project", [_project("proj-1", owner="pm-1")])
    conn.seed(
        "project_task",
        [_task("t-1", owner="pm-1", status="inProgress")],
    )
    task, outbox = workspace.recall_task(provider, task_id="t-1", actor="pm-1")
    assert task["owner"] is None
    assert task["status"] == "open"
    # The action row (recall, actor, previous owner).
    actions = conn.tables["project_task_action"]
    assert len(actions) == 1
    assert actions[0]["action"] == "recall"
    assert actions[0]["actor_user_id"] == "pm-1"
    assert actions[0]["previous_owner"] == "pm-1"
    assert actions[0]["new_owner"] is None
    # Exactly one assignment event (owner null + status open + recalled).
    assert len(outbox) == 1
    event = outbox[0].envelope["data"]["event"]
    assert event["action"] == "recalled"
    assert event["ownerUserId"] is None
    assert event["status"] == "open"
    assert outbox[0].envelope["subject"] == "t-1"


def test_recall_final_state_is_409(conn: FakeDSQL, provider: Any) -> None:
    conn.seed("project_customer_project", [_project("proj-1")])
    conn.seed("project_task", [_task("t-1", status="completed")])
    with pytest.raises(TmfApiError) as exc_info:
        workspace.recall_task(provider, task_id="t-1", actor="pm-1")
    assert exc_info.value.reason == "TaskFinalState"
    assert conn.tables.get("project_task_action", []) == []


def test_recall_on_closed_project_is_409(conn: FakeDSQL, provider: Any) -> None:
    conn.seed("project_customer_project", [_project("proj-1", state="closed")])
    conn.seed("project_task", [_task("t-1")])
    with pytest.raises(TmfApiError) as exc_info:
        workspace.recall_task(provider, task_id="t-1", actor="pm-1")
    assert exc_info.value.reason == "ProjectClosed"


# --------------------------------------------------------------------------
# bypass
# --------------------------------------------------------------------------


def test_bypass_requires_a_reason(conn: FakeDSQL, provider: Any) -> None:
    conn.seed("project_customer_project", [_project("proj-1")])
    conn.seed("project_task", [_task("t-1")])
    with pytest.raises(TmfApiError) as exc_info:
        workspace.bypass_task(provider, task_id="t-1", actor="pm-1", reason="  ")
    assert exc_info.value.reason == "BypassReasonRequired"
    # The task is unchanged.
    assert conn.tables["project_task"][0]["status"] == "open"


def test_bypass_sets_state_and_records_reason(conn: FakeDSQL, provider: Any) -> None:
    conn.seed("project_customer_project", [_project("proj-1")])
    conn.seed("project_task", [_task("t-1", due_date=PAST_DUE)])
    task, outbox = workspace.bypass_task(
        provider, task_id="t-1", actor="pm-1", reason="superseded by t-2"
    )
    assert task["status"] == "bypassed"
    actions = conn.tables["project_task_action"]
    assert len(actions) == 1
    assert actions[0]["action"] == "bypass"
    assert actions[0]["reason"] == "superseded by t-2"
    # Bypass rides the delivered state event (a pure state change).
    assert len(outbox) == 1
    assert (
        outbox[0].envelope["type"]
        == "galaxy.project-management.ProjectTaskStateChangeEvent"
    )


def test_bypassed_task_is_excluded_from_overdue(conn: FakeDSQL, provider: Any) -> None:
    conn.seed("project_customer_project", [_project("proj-1", owner="pm-1")])
    conn.seed(
        "project_task",
        [
            _task("t-open", owner="pm-1", status="open", due_date=PAST_DUE),
            _task("t-byp", owner="pm-1", status="bypassed", due_date=PAST_DUE),
        ],
    )
    _total, entries = workspace.list_overdue_tasks(
        provider, caller_sub="pm-1", roles=("customerProjectManager",)
    )
    ids = {entry["id"] for entry in entries}
    assert "t-open" in ids
    assert "t-byp" not in ids  # bypassed leaves the overdue collection


# --------------------------------------------------------------------------
# transfer
# --------------------------------------------------------------------------


def test_transfer_changes_owner_with_action_and_event(
    conn: FakeDSQL, provider: Any
) -> None:
    conn.seed("project_customer_project", [_project("proj-1", owner="pm-1")])
    conn.seed("project_task", [_task("t-1", owner="pm-1", status="inProgress")])
    task, outbox = workspace.transfer_task(
        provider, task_id="t-1", target_owner="pm-2", actor="pm-1"
    )
    assert task["owner"] == "pm-2"
    actions = conn.tables["project_task_action"]
    assert len(actions) == 1
    assert actions[0]["action"] == "transfer"
    assert actions[0]["previous_owner"] == "pm-1"
    assert actions[0]["new_owner"] == "pm-2"
    assert len(outbox) == 1
    assert outbox[0].envelope["data"]["event"]["action"] == "transferred"


# --------------------------------------------------------------------------
# Overdue — per-role scoping matrix (D8)
# --------------------------------------------------------------------------


def _seed_overdue_fixtures(conn: FakeDSQL) -> None:
    # pm-1 owns proj-1; pm-2 owns proj-2; both have one past-due open task.
    conn.seed(
        "project_customer_project",
        [
            _project("proj-1", customer="c-1", owner="pm-1"),
            _project("proj-2", customer="c-2", owner="pm-2"),
            _project("proj-3", customer="c-3", owner="pm-3"),
        ],
    )
    conn.seed(
        "project_task",
        [
            _task("t-1", project_id="proj-1", owner="pm-1", due_date=PAST_DUE),
            _task("t-2", project_id="proj-2", owner="pm-2", due_date=PAST_DUE),
            _task("t-3", project_id="proj-3", owner="pm-3", due_date=PAST_DUE),
        ],
    )
    # The supervision: pgm-1 oversees pm-1 (not pm-2).
    conn.seed(
        "identity_program_assignment",
        [
            {
                "id": "pa-1",
                "program_manager_user_id": "pgm-1",
                "project_manager_user_id": "pm-1",
                "assigned_at": NOW,
            }
        ],
    )


def test_overdue_pm_sees_only_owned_projects(conn: FakeDSQL, provider: Any) -> None:
    _seed_overdue_fixtures(conn)
    _total, entries = workspace.list_overdue_tasks(
        provider, caller_sub="pm-1", roles=("customerProjectManager",)
    )
    assert {entry["id"] for entry in entries} == {"t-1"}
    assert entries[0]["daysPastDue"] >= 0
    assert entries[0]["customerExternalId"] == "c-1"


def test_overdue_pgm_sees_supervised_scope(conn: FakeDSQL, provider: Any) -> None:
    _seed_overdue_fixtures(conn)
    _total, entries = workspace.list_overdue_tasks(
        provider, caller_sub="pgm-1", roles=("programManager",)
    )
    # pgm-1 oversees pm-1 → only proj-1's task.
    assert {entry["id"] for entry in entries} == {"t-1"}


def test_overdue_admin_sees_all(conn: FakeDSQL, provider: Any) -> None:
    _seed_overdue_fixtures(conn)
    _total, entries = workspace.list_overdue_tasks(
        provider, caller_sub="admin", roles=("admin",)
    )
    assert {entry["id"] for entry in entries} == {"t-1", "t-2", "t-3"}


def test_overdue_readonly_sees_all(conn: FakeDSQL, provider: Any) -> None:
    _seed_overdue_fixtures(conn)
    _total, entries = workspace.list_overdue_tasks(
        provider, caller_sub="ro-1", roles=("internalReadOnly",)
    )
    assert {entry["id"] for entry in entries} == {"t-1", "t-2", "t-3"}


def test_overdue_excludes_completed_and_future(conn: FakeDSQL, provider: Any) -> None:
    conn.seed("project_customer_project", [_project("proj-1", owner="pm-1")])
    conn.seed(
        "project_task",
        [
            _task("t-past", owner="pm-1", status="open", due_date=PAST_DUE),
            _task("t-done", owner="pm-1", status="completed", due_date=PAST_DUE),
            _task(
                "t-future",
                owner="pm-1",
                status="open",
                due_date=datetime(2030, 1, 1, tzinfo=UTC),
            ),
        ],
    )
    _total, entries = workspace.list_overdue_tasks(
        provider, caller_sub="pm-1", roles=("customerProjectManager",)
    )
    assert {entry["id"] for entry in entries} == {"t-past"}


# --------------------------------------------------------------------------
# My follow-ups (D9 — caller-scoped)
# --------------------------------------------------------------------------


def test_follow_ups_are_caller_scoped(conn: FakeDSQL, provider: Any) -> None:
    conn.seed(
        "project_customer_project",
        [
            _project("proj-1", owner="pm-1"),
            _project("proj-2", owner="pm-2"),  # not pm-1's
        ],
    )
    conn.seed(
        "project_task",
        [
            _task("t-1", project_id="proj-1", owner="pm-1", status="open"),
            _task(
                "t-2", project_id="proj-2", owner="pm-2", status="open"
            ),  # not pm-1's
            _task(
                "t-3", project_id="proj-1", owner="pm-1", status="completed"
            ),  # not open
        ],
    )
    conn.seed(
        "project_checklist",
        [
            {
                "id": "cl-1",
                "customer_project_id": "proj-1",
                "kind": "handoff",
                "template_id": None,
                "created_at": NOW,
            }
        ],
    )
    conn.seed(
        "project_checklist_item",
        [
            {
                "id": "ci-1",
                "project_checklist_id": "cl-1",
                "template_item_id": None,
                "item_key": None,
                "label": "My item",
                "mandatory": True,
                "state": "open",
                "assigned_to_user_id": "pm-1",
                "completed_by_user_id": None,
                "completed_at": None,
                "created_at": NOW,
            },
            {
                "id": "ci-2",
                "project_checklist_id": "cl-1",
                "template_item_id": None,
                "item_key": None,
                "label": "Other's item",
                "mandatory": False,
                "state": "open",
                "assigned_to_user_id": "pm-2",  # not pm-1's
                "completed_by_user_id": None,
                "completed_at": None,
                "created_at": NOW,
            },
        ],
    )
    follow_ups = workspace.get_my_follow_ups(provider, caller_sub="pm-1")
    assert [p["id"] for p in follow_ups["projects"]] == ["proj-1"]
    assert [t["id"] for t in follow_ups["tasks"]] == ["t-1"]
    assert [ci["id"] for ci in follow_ups["checklistItems"]] == ["ci-1"]
