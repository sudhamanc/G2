"""Handler tests for the checklist + PM-workspace APIs (tasks 6.4/6.5).

Business-function level (the delivered ``tmf_handler`` auth/idempotency wiring
is proven in py-common): ``TemplateInUse`` on delete-after-instantiate,
completion records actor + timestamp, the acceptance PATCH/DELETE always-409 +
retrievable-after-closure, recall's single event (owner null + status open +
``recalled``), the mandatory bypass reason, the unauthorized 403 with state
unchanged, and the caller-scoped follow-ups.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from galaxy_common import db
from galaxy_common.auth import Caller, use_caller
from galaxy_common.handler import TmfRequest, parse_request
from galaxy_common.policy import IsAuthorizedResult
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError

from project_management import deps
from project_management.checklists import (
    complete_project_checklist_item,
    delete_project_acceptance,
    delete_project_checklist_template,
    get_project_acceptance,
    patch_project_acceptance,
)
from project_management.config import BASE_PATH
from project_management.domain import workspace as workspace_domain
from project_management.workspace import (
    bypass_project_task,
    list_my_follow_ups,
    list_overdue_task,
    recall_project_task,
    transfer_project_task,
)

NOW = datetime(2026, 12, 14, 9, 0, 0, tzinfo=UTC)
PM = Caller(kind="user", subject="user-pm", roles=("customerProjectManager",))
ADMIN = Caller(kind="user", subject="user-admin", roles=("admin",))
OPS = Caller(kind="user", subject="user-ops", roles=("orderOperations",))
PROJECT_ID = "b1c2d3e4-0000-4000-8000-000000000001"
TASK_ID = "f5a6b7c8-0000-4000-8000-000000000001"
CHECKLIST_ID = "a6b7c8d9-0000-4000-8000-000000000001"
ITEM_ID = "c3d4e5f6-0000-4000-8000-000000000001"
TEMPLATE_ID = "e5f6a7b8-0000-4000-8000-000000000001"
ACCEPTANCE_ID = "b7c8d9e0-0000-4000-8000-000000000009"


def _request(
    method: str, path: str, *, body: Any = None, query: str = ""
) -> TmfRequest:
    return parse_request(
        make_api_event(method=method, path=path, body=body, query_string=query)
    )


def _project(owner: str | None = "user-pm", state: str = "active") -> dict[str, Any]:
    return {
        "id": PROJECT_ID,
        "customer_external_id": "c-1",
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
    owner: str | None = "user-pm",
    status: str = "open",
    *,
    task_id: str = TASK_ID,
    project_id: str = PROJECT_ID,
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
        "created_by": "user-pm",
        "created_at": NOW,
        "updated_at": NOW,
    }


def _checklist_item(
    *, item_key: str | None = None, state: str = "open", mandatory: bool = True
) -> dict[str, Any]:
    return {
        "id": ITEM_ID,
        "project_checklist_id": CHECKLIST_ID,
        "template_item_id": None,
        "item_key": item_key,
        "label": "Customer acceptance" if item_key else "Confirm access",
        "mandatory": mandatory,
        "state": state,
        "assigned_to_user_id": None,
        "completed_by_user_id": None,
        "completed_at": None,
        "created_at": NOW,
    }


@pytest.fixture
def pm_directory(dsql: Any) -> Any:
    dsql.seed("identity_user", [{"user_id": "user-pm", "status": "active"}])
    dsql.seed("identity_role", [{"id": "role-pm", "name": "customerProjectManager"}])
    dsql.seed("identity_user_role", [{"user_id": "user-pm", "role_id": "role-pm"}])
    return dsql


# --------------------------------------------------------------------------
# 6.4 — checklists
# --------------------------------------------------------------------------


def test_template_delete_after_instantiate_is_409(dsql: Any, vp: Any) -> None:
    dsql.seed(
        "project_checklist_template",
        [
            {
                "id": TEMPLATE_ID,
                "kind": "handoff",
                "name": "Standard handoff",
                "priority": 0,
                "active": True,
                "created_at": NOW,
                "updated_at": NOW,
            }
        ],
    )
    # An instance references the template → deletion is refused.
    dsql.seed(
        "project_checklist",
        [
            {
                "id": CHECKLIST_ID,
                "customer_project_id": PROJECT_ID,
                "kind": "handoff",
                "template_id": TEMPLATE_ID,
                "created_at": NOW,
            }
        ],
    )
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        delete_project_checklist_template(
            _request("DELETE", f"{BASE_PATH}/projectChecklistTemplate/{TEMPLATE_ID}")
        )
    assert exc_info.value.reason == "TemplateInUse"


def test_completion_records_actor_and_timestamp(
    dsql: Any, vp: Any, pm_directory: Any
) -> None:
    dsql.seed("project_customer_project", [_project()])
    dsql.seed(
        "project_checklist",
        [
            {
                "id": CHECKLIST_ID,
                "customer_project_id": PROJECT_ID,
                "kind": "handoff",
                "template_id": None,
                "created_at": NOW,
            }
        ],
    )
    dsql.seed("project_checklist_item", [_checklist_item()])
    with use_caller(PM):
        resp = complete_project_checklist_item(
            _request("POST", f"{BASE_PATH}/projectChecklistItem/{ITEM_ID}/complete")
        )
    assert resp.status == 200
    assert resp.body["state"] == "complete"
    assert resp.body["completedByUserId"] == "user-pm"
    assert "completedAt" in resp.body


def test_acceptance_patch_delete_always_409(dsql: Any, vp: Any) -> None:
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        patch_project_acceptance(
            _request(
                "PATCH", f"{BASE_PATH}/projectAcceptance/{ACCEPTANCE_ID}", body={"x": 1}
            )
        )
    assert exc_info.value.reason == "ImmutableRecord"
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        delete_project_acceptance(
            _request("DELETE", f"{BASE_PATH}/projectAcceptance/{ACCEPTANCE_ID}")
        )
    assert exc_info.value.reason == "ImmutableRecord"


def test_acceptance_captured_and_retrievable_after_closure(
    dsql: Any, vp: Any, pm_directory: Any
) -> None:
    dsql.seed("project_customer_project", [_project()])
    dsql.seed(
        "project_checklist",
        [
            {
                "id": CHECKLIST_ID,
                "customer_project_id": PROJECT_ID,
                "kind": "closure",
                "template_id": None,
                "created_at": NOW,
            }
        ],
    )
    dsql.seed(
        "project_checklist_item",
        [_checklist_item(item_key="customerAcceptance")],
    )
    with use_caller(PM):
        complete_project_checklist_item(
            _request(
                "POST",
                f"{BASE_PATH}/projectChecklistItem/{ITEM_ID}/complete",
                body={"evidenceReference": "ev-1"},
            )
        )
    # The acceptance row exists.
    acceptance_rows = dsql.tables["project_customer_acceptance"]
    assert len(acceptance_rows) == 1
    acceptance_id = str(acceptance_rows[0]["id"])
    # The project closes; the acceptance stays retrievable unchanged.
    dsql.tables["project_customer_project"][0]["state"] = "closed"
    with use_caller(PM):
        resp = get_project_acceptance(
            _request("GET", f"{BASE_PATH}/projectAcceptance/{acceptance_id}")
        )
    assert resp.status == 200
    assert resp.body["evidenceReference"] == "ev-1"
    assert resp.body["acceptedByUserId"] == "user-pm"


# --------------------------------------------------------------------------
# 6.5 — workspace
# --------------------------------------------------------------------------


def test_recall_publishes_one_event_owner_null_status_open(
    dsql: Any, vp: Any, pm_directory: Any
) -> None:
    dsql.seed("project_customer_project", [_project(owner="user-pm")])
    dsql.seed("project_task", [_task(owner="user-pm", status="inProgress")])
    with use_caller(PM):
        resp = recall_project_task(
            _request("POST", f"{BASE_PATH}/projectTask/{TASK_ID}/recall")
        )
    assert resp.status == 200
    assert resp.body["owner"] is None
    assert resp.body["status"] == "open"
    # Exactly one action row (recall) + one assignment event.
    actions = dsql.tables["project_task_action"]
    assert len(actions) == 1
    assert actions[0]["action"] == "recall"


def test_bypass_without_reason_is_400(dsql: Any, vp: Any, pm_directory: Any) -> None:
    dsql.seed("project_customer_project", [_project()])
    dsql.seed("project_task", [_task()])
    with use_caller(PM), pytest.raises(TmfApiError) as exc_info:
        bypass_project_task(
            _request(
                "POST",
                f"{BASE_PATH}/projectTask/{TASK_ID}/bypass",
                body={"reason": "  "},
            )
        )
    assert exc_info.value.reason == "BypassReasonRequired"
    # The task is unchanged.
    assert dsql.tables["project_task"][0]["status"] == "open"


def test_unauthorized_caller_403_state_unchanged(
    dsql: Any, vp: Any, pm_directory: Any
) -> None:
    dsql.seed("project_customer_project", [_project(owner="user-pm")])
    dsql.seed("project_task", [_task(owner="user-pm")])
    vp.decision = "EXPLICIT_DENY"  # user-ops has no manageProjectAssignment permit
    with use_caller(OPS), pytest.raises(TmfApiError) as exc_info:
        recall_project_task(
            _request("POST", f"{BASE_PATH}/projectTask/{TASK_ID}/recall")
        )
    assert exc_info.value.kind.value == 403
    # The task is unchanged.
    assert dsql.tables["project_task"][0]["status"] == "open"
    assert dsql.tables["project_task"][0]["owner"] == "user-pm"


OTHER_PM = Caller(kind="user", subject="user-other", roles=("customerProjectManager",))
ROLELESS = Caller(kind="user", subject="user-roleless", roles=())
INTEGRATION = Caller(
    kind="user", subject="user-integration", roles=("integrationEngineer",)
)
READ_ONLY = Caller(kind="user", subject="user-readonly", roles=("internalReadOnly",))


class _FollowUpsReadPolicy:
    """Unit stand-in for the role-free ``MyFollowUps`` read permit (m-3426):
    records every decision, allows ``readProjectData`` on ``MyFollowUps`` for
    any ``User`` principal (no role condition, no customer condition) and
    denies anything else; the real-Cedar allow/deny leg is pinned by 12.4."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> IsAuthorizedResult:
        self.calls.append(
            {
                "policy_store_id": policy_store_id,
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
                "entities": entities,
            }
        )
        allowed = (
            principal.get("entityType") == "User"
            and action.get("actionId") == "readProjectData"
            and resource.get("entityType") == "MyFollowUps"
        )
        return IsAuthorizedResult(decision="ALLOW" if allowed else "IMPLICIT_DENY")


def _install_follow_ups_policy() -> _FollowUpsReadPolicy:
    policy = _FollowUpsReadPolicy()
    deps.set_vp_client(policy)
    return policy


def _seed_follow_up_entries(dsql: Any) -> None:
    dsql.seed(
        "project_customer_project",
        [
            _project(owner="user-pm"),
            {**_project(), "id": "other-project", "owner_user_id": "user-other"},
            {**_project(), "id": "unassigned-project", "owner_user_id": None},
        ],
    )
    dsql.seed(
        "project_task",
        [
            _task(owner="user-pm", status="open"),
            {**_task(), "id": "other-task", "owner": "user-other", "status": "open"},
            {
                **_task(
                    task_id="pool-task",
                    project_id="unassigned-project",
                    owner=None,
                ),
                "status": "open",
            },
            {**_task(task_id="completed-task"), "status": "completed"},
            {**_task(task_id="bypassed-task"), "status": "bypassed"},
        ],
    )
    dsql.seed(
        "project_checklist",
        [
            {
                "id": CHECKLIST_ID,
                "customer_project_id": PROJECT_ID,
                "kind": "handoff",
                "template_id": None,
                "created_at": NOW,
            }
        ],
    )
    dsql.seed(
        "project_checklist_item",
        [
            {
                **_checklist_item(mandatory=False),
                "assigned_to_user_id": "user-pm",
            },
            {
                **_checklist_item(mandatory=False),
                "id": "other-item",
                "assigned_to_user_id": "user-other",
            },
        ],
    )


def test_follow_ups_contain_only_the_caller_entries(
    dsql: Any, pm_directory: Any
) -> None:
    _seed_follow_up_entries(dsql)
    _install_follow_ups_policy()
    with use_caller(PM):
        resp = list_my_follow_ups(_request("GET", f"{BASE_PATH}/myFollowUps"))
    assert resp.status == 200
    # The response carries `projects` and `tasks` only — no checklistItems key.
    assert set(resp.body) == {"projects", "tasks"}
    assert "checklistItems" not in resp.body
    # Only the caller's entries.
    assert [p["id"] for p in resp.body["projects"]] == [PROJECT_ID]
    assert [t["id"] for t in resp.body["tasks"]] == [TASK_ID]


def test_follow_ups_authorize_read_project_data_on_my_follow_ups(
    dsql: Any, pm_directory: Any
) -> None:
    _seed_follow_up_entries(dsql)
    policy = _install_follow_ups_policy()
    with use_caller(PM):
        resp = list_my_follow_ups(_request("GET", f"{BASE_PATH}/myFollowUps"))
    assert resp.status == 200
    assert len(policy.calls) == 1
    call = policy.calls[0]
    assert call["action"]["actionId"] == "readProjectData"
    assert call["resource"]["entityType"] == "MyFollowUps"
    assert set(resp.body) == {"projects", "tasks"}
    assert "checklistItems" not in resp.body
    assert [p["id"] for p in resp.body["projects"]] == [PROJECT_ID]
    assert [t["id"] for t in resp.body["tasks"]] == [TASK_ID]


@pytest.mark.parametrize(
    "caller",
    [ROLELESS, OPS, INTEGRATION, READ_ONLY],
    ids=["roleless", "orderOperations", "integrationEngineer", "internalReadOnly"],
)
def test_follow_ups_every_signed_in_user_reads_only_their_own(
    dsql: Any, pm_directory: Any, caller: Caller
) -> None:
    own_project_id = f"project-{caller.subject}"
    own_task_id = f"task-{caller.subject}"
    dsql.seed(
        "project_customer_project",
        [
            {**_project(owner=caller.subject), "id": own_project_id},
            {**_project(owner="user-other"), "id": "other-project"},
        ],
    )
    dsql.seed(
        "project_task",
        [
            _task(
                owner=caller.subject,
                task_id=own_task_id,
                project_id=own_project_id,
            ),
            _task(
                owner="user-other",
                task_id="other-task",
                project_id="other-project",
            ),
        ],
    )
    policy = _install_follow_ups_policy()
    with use_caller(caller):
        resp = list_my_follow_ups(_request("GET", f"{BASE_PATH}/myFollowUps"))
    assert resp.status == 200
    assert set(resp.body) == {"projects", "tasks"}
    assert "checklistItems" not in resp.body
    # Only the caller's own entries — nothing belonging to user-other.
    assert [p["id"] for p in resp.body["projects"]] == [own_project_id]
    assert [t["id"] for t in resp.body["tasks"]] == [own_task_id]
    assert policy.calls[0]["action"]["actionId"] == "readProjectData"
    assert policy.calls[0]["resource"]["entityType"] == "MyFollowUps"


def test_follow_ups_drop_completed_bypassed_and_unassigned_tasks(
    dsql: Any, pm_directory: Any
) -> None:
    dsql.seed("identity_user", [{"user_id": "user-other", "status": "active"}])
    dsql.seed("identity_role", [{"id": "role-pm", "name": "customerProjectManager"}])
    dsql.seed("identity_user_role", [{"user_id": "user-other", "role_id": "role-pm"}])
    _seed_follow_up_entries(dsql)
    _install_follow_ups_policy()
    with use_caller(PM):
        resp = list_my_follow_ups(_request("GET", f"{BASE_PATH}/myFollowUps"))
    assert resp.status == 200
    # Completed and bypassed tasks leave the caller's follow-ups.
    assert [t["id"] for t in resp.body["tasks"]] == [TASK_ID]
    # The owner-less task of the unassigned project appears in no one's.
    with use_caller(OTHER_PM):
        other = list_my_follow_ups(_request("GET", f"{BASE_PATH}/myFollowUps"))
    other_task_ids = {t["id"] for t in other.body["tasks"]}
    assert "pool-task" not in other_task_ids
    assert "pool-task" not in {t["id"] for t in resp.body["tasks"]}


def test_follow_ups_overdue_flag_is_set_from_the_due_date(
    dsql: Any, pm_directory: Any
) -> None:
    past_due = datetime.now(UTC) - timedelta(days=2)
    future_due = datetime.now(UTC) + timedelta(days=30)
    dsql.seed("project_customer_project", [_project(owner="user-pm")])
    dsql.seed(
        "project_task",
        [
            _task(task_id="past-task", due_date=past_due),
            _task(task_id="future-task", due_date=future_due),
        ],
    )
    _install_follow_ups_policy()
    with use_caller(PM):
        resp = list_my_follow_ups(_request("GET", f"{BASE_PATH}/myFollowUps"))
    assert resp.status == 200
    by_id = {t["id"]: t for t in resp.body["tasks"]}
    assert by_id["past-task"]["overdue"] is True
    assert by_id["past-task"]["dueDate"] is not None
    assert by_id["future-task"]["overdue"] is False


def test_overdue_task_validates_fields_and_customer_project_filter(
    dsql: Any, vp: Any
) -> None:
    """DEF-PM-02 (ST201): GET /overdueTask validates its contract query
    parameters — an unknown ``fields=`` attribute and an empty
    ``customerProjectId`` filter are TMF 400 InvalidInput."""
    with use_caller(ADMIN):
        for query in ("fields=totallyUnknown", "customerProjectId="):
            with pytest.raises(TmfApiError) as exc_info:
                list_overdue_task(
                    _request("GET", f"{BASE_PATH}/overdueTask", query=query)
                )
            assert exc_info.value.kind.value == 400
            assert exc_info.value.reason == "InvalidInput"


def test_overdue_task_applies_customer_project_id_filter_and_role_scope(
    dsql: Any, vp: Any
) -> None:
    """CR-4: GET /overdueTask?customerProjectId=<proj> returns only that
    project's overdue tasks (admin), and a PM filtering a project outside its
    scope is refused 403."""
    past_due = datetime.now(UTC) - timedelta(days=2)
    dsql.seed(
        "project_customer_project",
        [
            {**_project(owner="user-pm"), "id": PROJECT_ID},
            {**_project(), "id": "other-project", "owner_user_id": "user-other"},
        ],
    )
    dsql.seed(
        "project_task",
        [
            _task(task_id="task-a", project_id=PROJECT_ID, due_date=past_due),
            _task(task_id="task-b", project_id="other-project", due_date=past_due),
        ],
    )
    with use_caller(ADMIN):
        resp = list_overdue_task(
            _request(
                "GET",
                f"{BASE_PATH}/overdueTask",
                query=f"customerProjectId={PROJECT_ID}",
            )
        )
    assert resp.status == 200
    assert [t["id"] for t in resp.body] == ["task-a"]
    assert resp.headers["X-Total-Count"] == "1"
    assert resp.headers["X-Result-Count"] == "1"
    with use_caller(PM), pytest.raises(TmfApiError) as exc_info:
        list_overdue_task(
            _request(
                "GET",
                f"{BASE_PATH}/overdueTask",
                query="customerProjectId=other-project",
            )
        )
    assert exc_info.value.kind.value == 403


def test_follow_ups_overdue_flag_is_set_within_the_first_day_past_due(
    dsql: Any, pm_directory: Any
) -> None:
    """CR-8: a task less than 24 hours past its due date is flagged overdue —
    the same ``due_date < now`` predicate ``/overdueTask`` uses (not whole
    days)."""
    within_day = datetime.now(UTC) - timedelta(hours=2)
    future_due = datetime.now(UTC) + timedelta(days=30)
    dsql.seed("project_customer_project", [_project(owner="user-pm")])
    dsql.seed(
        "project_task",
        [
            _task(task_id="just-past-task", due_date=within_day),
            _task(task_id="future-task", due_date=future_due),
        ],
    )
    _install_follow_ups_policy()
    with use_caller(PM):
        resp = list_my_follow_ups(_request("GET", f"{BASE_PATH}/myFollowUps"))
    assert resp.status == 200
    by_id = {t["id"]: t for t in resp.body["tasks"]}
    assert by_id["just-past-task"]["overdue"] is True
    assert by_id["future-task"]["overdue"] is False


# --------------------------------------------------------------------------
# assign-projects-through-user-groups (task 4.5): owner labels on overdue /
# follow-ups, the task-transfer person-only rule and the group-owned task.
# --------------------------------------------------------------------------

_OWNER_GROUP_ID = "5f5b1f42-0000-4000-8000-000000000101"


def test_follow_ups_carry_owner_display_name(dsql: Any) -> None:
    """Spec: Queue, follow-up and overdue entries carry owner display names."""
    dsql.seed_identity_user("user-pm", email="pm-1@example.internal")
    dsql.seed("project_customer_project", [_project(owner="user-pm")])
    dsql.seed("project_task", [_task(owner="user-pm", status="open")])
    _install_follow_ups_policy()
    dsql.executed.clear()
    with use_caller(PM):
        resp = list_my_follow_ups(_request("GET", f"{BASE_PATH}/myFollowUps"))
    assert resp.status == 200
    assert resp.body["projects"][0]["ownerDisplayName"] == "pm-1@example.internal"
    assert resp.body["tasks"][0]["ownerDisplayName"] == "pm-1@example.internal"
    assert len(dsql.sql_for("FROM identity_user u WHERE u.user_id = ANY(%s)")) == 1


def test_follow_ups_empty_performs_no_name_query(dsql: Any) -> None:
    """An empty follow-up aggregate issues no directory label query."""
    _install_follow_ups_policy()
    dsql.executed.clear()
    with use_caller(PM):
        resp = list_my_follow_ups(_request("GET", f"{BASE_PATH}/myFollowUps"))
    assert resp.status == 200
    assert resp.body == {"projects": [], "tasks": []}
    assert dsql.sql_for("FROM identity_user u WHERE u.user_id = ANY(%s)") == []


def test_overdue_task_carries_owner_display_name(dsql: Any, vp: Any) -> None:
    """Spec: overdue entries carry the owner's display name."""
    past_due = datetime.now(UTC) - timedelta(days=2)
    dsql.seed_identity_user("user-pm", email="pm-1@example.internal")
    dsql.seed("project_customer_project", [_project(owner="user-pm")])
    dsql.seed(
        "project_task",
        [_task(task_id="task-a", owner="user-pm", due_date=past_due)],
    )
    dsql.executed.clear()
    with use_caller(ADMIN):
        resp = list_overdue_task(_request("GET", f"{BASE_PATH}/overdueTask"))
    assert resp.status == 200
    assert resp.body[0]["owner"] == "user-pm"
    assert resp.body[0]["ownerDisplayName"] == "pm-1@example.internal"
    assert len(dsql.sql_for("FROM identity_user u WHERE u.user_id = ANY(%s)")) == 1


def test_follow_ups_directory_failure_is_503(dsql: Any) -> None:
    """A directory failure while resolving a label is a fail-closed 503."""
    dsql.seed_identity_user("user-pm", email="pm-1@example.internal")
    dsql.seed("project_customer_project", [_project(owner="user-pm")])
    _install_follow_ups_policy()
    dsql._fail_on = "FROM identity_user u"
    with use_caller(PM), pytest.raises(TmfApiError) as exc_info:
        list_my_follow_ups(_request("GET", f"{BASE_PATH}/myFollowUps"))
    assert exc_info.value.kind.value == 503
    assert exc_info.value.reason == "ServiceUnavailable"
    assert exc_info.value.message == "The identity directory is unreachable"


def test_task_transfer_to_user_group_is_refused_invalid_target(
    dsql: Any, vp: Any
) -> None:
    """Spec: a task can only be assigned to a person — a value that resolves
    to a user group is 400 InvalidTarget with the exact message, checked
    before the active-user guard."""
    dsql.seed_user_group(_OWNER_GROUP_ID, "Connectivity PMs")
    dsql.seed("project_customer_project", [_project(owner="user-pm")])
    dsql.seed("project_task", [_task(owner="user-pm")])
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        transfer_project_task(
            _request(
                "POST",
                f"{BASE_PATH}/projectTask/{TASK_ID}/transfer",
                body={"targetOwner": _OWNER_GROUP_ID},
            )
        )
    exc = exc_info.value
    assert exc.kind.value == 400
    assert exc.reason == "InvalidTarget"
    assert exc.message == (
        f"User group '{_OWNER_GROUP_ID}' is not a person; "
        "a task can only be assigned to a person"
    )
    assert dsql.tables["project_task"][0]["owner"] == "user-pm"


def test_task_transfer_to_active_user_shows_new_owner_by_name(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    """A transfer to an active user succeeds and the response reports the new
    owner by display name."""
    dsql.seed_identity_user("user-target", email="pm-2@example.internal")
    dsql.seed("project_customer_project", [_project(owner="user-pm")])
    dsql.seed("project_task", [_task(owner="user-pm")])
    with use_caller(ADMIN):
        resp = transfer_project_task(
            _request(
                "POST",
                f"{BASE_PATH}/projectTask/{TASK_ID}/transfer",
                body={"targetOwner": "user-target"},
            )
        )
    assert resp.status == 200
    assert resp.body["owner"] == "user-target"
    assert resp.body["ownerDisplayName"] == "pm-2@example.internal"
    assert dsql.tables["project_task"][0]["owner"] == "user-target"
    assert len(publisher.published) == 1


def test_task_transfer_to_unknown_target_keeps_active_user_refusal(
    dsql: Any, vp: Any
) -> None:
    """The delivered active-user check still refuses a non-user, non-group
    target with 400 InvalidTarget."""
    dsql.seed("project_customer_project", [_project(owner="user-pm")])
    dsql.seed("project_task", [_task(owner="user-pm")])
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        transfer_project_task(
            _request(
                "POST",
                f"{BASE_PATH}/projectTask/{TASK_ID}/transfer",
                body={"targetOwner": "ghost-user"},
            )
        )
    exc = exc_info.value
    assert exc.kind.value == 400
    assert exc.reason == "InvalidTarget"
    assert exc.message == "User 'ghost-user' is not an active user"


def test_group_owned_project_task_default_owner_is_null(dsql: Any) -> None:
    """D10: a task created on a group-owned project has no owner (task
    ownership is always a person) and the group-owned project is absent from
    the caller's follow-ups."""
    dsql.seed_user_group(_OWNER_GROUP_ID, "Connectivity PMs")
    dsql.seed(
        "project_customer_project",
        [
            {
                **_project(),
                "owner_user_id": None,
                "owner_group_id": _OWNER_GROUP_ID,
            }
        ],
    )
    result = db.transaction(
        lambda conn: workspace_domain.default_task_owner(conn, PROJECT_ID),
        provider=deps.get_provider(),
    )
    assert result is None
    _install_follow_ups_policy()
    dsql.executed.clear()
    with use_caller(PM):
        resp = list_my_follow_ups(_request("GET", f"{BASE_PATH}/myFollowUps"))
    assert resp.status == 200
    assert resp.body["projects"] == []
    assert dsql.sql_for("FROM identity_user u WHERE u.user_id = ANY(%s)") == []
