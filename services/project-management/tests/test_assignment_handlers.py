"""Handler tests for the project-assignment + rule-CRUD API (tasks 6.2/6.3).

Business-function level (the delivered ``tmf_handler`` auth/idempotency wiring
is proven in py-common and the delivered command suites): the queue role
gating, the claim race (one 200 / one 409), the TM-2 coverage guard, the
closed-project guard, the readiness gate naming the open items, and the TM-3
rule-maintenance scoping + TM-5 audit.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import pytest
from galaxy_common.auth import Caller, use_caller
from galaxy_common.handler import TmfRequest, parse_request
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError

from project_management import workspace
from project_management.assignment import (
    assign_customer_project,
    assign_customer_project_handler,
    claim_customer_project,
    create_project_assignment_rule,
    get_project_assignment_rule,
    list_assignment_target,
    list_group_queue,
    list_project_assignment_rule,
    list_unassigned_queue,
    mark_project_ready_for_execution,
    patch_project_assignment_rule,
    transfer_customer_project,
)
from project_management.config import BASE_PATH

NOW = datetime(2026, 12, 14, 9, 0, 0, tzinfo=UTC)
# The path id is validated as a UUID (uuid_or_404) before any query.
PROJECT_ID = "b1c2d3e4-0000-4000-8000-000000000003"
PM = Caller(kind="user", subject="user-pm", roles=("customerProjectManager",))
PM1 = Caller(kind="user", subject="user-pm1", roles=("customerProjectManager",))
PM2 = Caller(kind="user", subject="user-pm2", roles=("customerProjectManager",))
PM3 = Caller(kind="user", subject="user-pm3", roles=("customerProjectManager",))
PM4 = Caller(kind="user", subject="user-pm4", roles=("customerProjectManager",))
PGM = Caller(kind="user", subject="user-pgm", roles=("programManager",))
ADMIN = Caller(kind="user", subject="user-admin", roles=("admin",))
ADMIN_PM = Caller(
    kind="user",
    subject="user-admin",
    roles=("admin", "customerProjectManager"),
)
OPS = Caller(kind="user", subject="user-ops", roles=("orderOperations",))
RO = Caller(kind="user", subject="user-ro", roles=("internalReadOnly",))
ROLELESS = Caller(kind="user", subject="user-roleless", roles=())
CUSTOMER = "c-1"
# User-group fixtures (assign-projects-through-user-groups).
GROUP_ID = "5f5b1f42-0000-4000-8000-000000000101"
GROUP2_ID = "5f5b1f42-0000-4000-8000-000000000102"
GROUP_NAME = "Connectivity PMs"
GROUP2_NAME = "Field Services"
UNKNOWN_GROUP_ID = "5f5b1f42-0000-4000-8000-000000000999"
PM_ROLE_ID = "role-pm"
TASK_ID = "c3d4e5f6-0000-4000-8000-000000000001"


def _request(
    method: str, path: str, *, body: Any = None, query: str = ""
) -> TmfRequest:
    return parse_request(
        make_api_event(method=method, path=path, body=body, query_string=query)
    )


def _project_row(
    project_id: str,
    *,
    customer: str = CUSTOMER,
    owner: str | None = None,
    owner_group: str | None = None,
    state: str = "active",
    created_at: datetime = NOW,
) -> dict[str, Any]:
    return {
        "id": project_id,
        "customer_external_id": customer,
        "name": "Acme",
        "description": None,
        "state": state,
        "source": "orderFeed",
        "created_at": created_at,
        "updated_at": created_at,
        "owner_user_id": owner,
        "owner_group_id": owner_group,
        "execution_readiness": "pending",
    }


def _seed_pm_directory(conn: Any) -> None:
    """The identity directory for the PM principal (the coverage guard reads
    it): active + holds the project-manager role + covers CUSTOMER."""
    conn.seed(
        "identity_user",
        [
            {"user_id": "user-pm", "status": "active"},
            {"user_id": "user-pgm", "status": "active"},
        ],
    )
    conn.seed("identity_role", [{"id": "role-pm", "name": "customerProjectManager"}])
    conn.seed("identity_user_role", [{"user_id": "user-pm", "role_id": "role-pm"}])
    # The dsql fixture already seeds identity_customer_assignment (user-pm → c-1).


def _seed_two_pm_directory(conn: Any) -> None:
    """The PM directory plus a second covering PM (user-pm2) — the staggered
    loser claims a project owned by user-pm."""
    _seed_pm_directory(conn)
    conn.seed("identity_user", [{"user_id": "user-pm2", "status": "active"}])
    conn.seed("identity_user_role", [{"user_id": "user-pm2", "role_id": "role-pm"}])
    conn.seed(
        "identity_customer_assignment",
        [{"user_id": "user-pm2", "customer_key": CUSTOMER}],
    )


@pytest.fixture
def dsql_seed():
    # The conftest ``dsql`` fixture provides the FakeDSQL + provider; this
    # helper seeds the directory for the PM principal.
    yield


def test_queue_lists_unassigned_and_gates_roles(dsql: Any, vp: Any) -> None:
    _seed_pm_directory(dsql)
    dsql.seed(
        "project_customer_project",
        [
            _project_row(PROJECT_ID, owner=None),
            _project_row("proj-owned", owner="user-pm"),
        ],
    )
    with use_caller(PM):
        resp = list_unassigned_queue(_request("GET", f"{BASE_PATH}/unassignedQueue"))
    assert resp.status == 200
    ids = {item["id"] for item in resp.body}
    assert ids == {PROJECT_ID}  # the owned project is not in the queue
    assert resp.headers["X-Total-Count"] == "1"


def test_queue_refused_for_unauthorized_role(dsql: Any, vp: Any) -> None:
    _seed_pm_directory(dsql)
    dsql.seed("project_customer_project", [_project_row(PROJECT_ID, owner=None)])
    vp.decision = "EXPLICIT_DENY"  # orderOperations has no UnassignedQueue permit
    with use_caller(OPS), pytest.raises(TmfApiError) as exc_info:
        list_unassigned_queue(_request("GET", f"{BASE_PATH}/unassignedQueue"))
    assert exc_info.value.kind.value == 403


def test_unassigned_queue_returns_summary_only_entries(dsql: Any, vp: Any) -> None:
    """DEF-PM-01 (contract › UnassignedQueueEntry): GET /unassignedQueue lists
    summary-only entries — ``@type`` ``UnassignedQueueEntry`` (id, name,
    description, customer reference, state, readiness, timestamps) with no
    CustomerProject detail (no source, ownerUserId, sites or tasks)."""
    dsql.seed(
        "project_customer_project",
        [{**_project_row(PROJECT_ID, owner=None), "description": "Summary text"}],
    )
    with use_caller(PM):
        resp = list_unassigned_queue(_request("GET", f"{BASE_PATH}/unassignedQueue"))
    assert resp.status == 200
    assert len(resp.body) == 1
    entry = resp.body[0]
    assert entry["@type"] == "UnassignedQueueEntry"
    allowed_keys = {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "name",
        "description",
        "customerExternalId",
        "state",
        "executionReadiness",
        "createdDate",
        "lastUpdated",
    }
    assert set(entry) <= allowed_keys, sorted(set(entry) - allowed_keys)
    assert "source" not in entry and "ownerUserId" not in entry
    assert entry["id"] == PROJECT_ID
    assert entry["href"] == f"{BASE_PATH}/customerProject/{PROJECT_ID}"
    assert entry["name"] == "Acme"
    assert entry["description"] == "Summary text"
    assert entry["customerExternalId"] == CUSTOMER
    assert entry["state"] == "active"
    assert entry["executionReadiness"] == "pending"
    assert entry["createdDate"] == NOW.isoformat()


def test_unassigned_queue_fields_allow_list_is_the_summary_schema(
    dsql: Any, vp: Any
) -> None:
    """DEF-PM-01 (contract › UnassignedQueueEntryFields): ``fields=`` over the
    queue validates against the summary allow-list — an attribute outside it
    (``source``) is a TMF 400 InvalidInput; a valid selection projects the
    summary fields and keeps the required ones."""
    dsql.seed("project_customer_project", [_project_row(PROJECT_ID, owner=None)])
    with use_caller(PM), pytest.raises(TmfApiError) as exc_info:
        list_unassigned_queue(
            _request("GET", f"{BASE_PATH}/unassignedQueue", query="fields=source")
        )
    assert exc_info.value.kind.value == 400
    assert exc_info.value.reason == "InvalidInput"
    with use_caller(PM):
        resp = list_unassigned_queue(
            _request("GET", f"{BASE_PATH}/unassignedQueue", query="fields=name")
        )
    assert resp.status == 200
    assert "name" in resp.body[0]
    # Required attributes survive the projection; unselected optional ones drop.
    assert "customerExternalId" in resp.body[0]
    assert "executionReadiness" not in resp.body[0]


def test_list_assignment_rule_validates_query_parameters(dsql: Any, vp: Any) -> None:
    """DEF-PM-02 (ST201): the rule collection validates its contract query
    parameters — unknown ``fields=``, a non-boolean ``active`` value and an
    empty ``customerExternalId`` filter are TMF 400 InvalidInput."""
    with use_caller(ADMIN):
        for query in (
            "fields=totallyUnknown",
            "active=not-a-bool",
            "customerExternalId=",
        ):
            with pytest.raises(TmfApiError) as exc_info:
                list_project_assignment_rule(
                    _request("GET", f"{BASE_PATH}/projectAssignmentRule", query=query)
                )
            assert exc_info.value.kind.value == 400
            assert exc_info.value.reason == "InvalidInput"


def test_claim_success_and_race_one_200_one_409(dsql: Any, vp: Any) -> None:
    _seed_pm_directory(dsql)
    dsql.seed("project_customer_project", [_project_row(PROJECT_ID, owner=None)])
    path = f"{BASE_PATH}/customerProject/{PROJECT_ID}/claim"
    with use_caller(PM):
        resp = claim_customer_project(_request("POST", path))
    assert resp.status == 200
    assert resp.body["ownerUserId"] == "user-pm"
    # Exactly one history row + one assignment event.
    assert len(dsql.tables["project_assignment_history"]) == 1
    # The conditional-UPDATE invariant: a second claim on the now-owned project
    # matches 0 rows and is refused 409 AlreadyClaimed with NO second history
    # row. (The owner re-claims here — the authorized loser path; the true
    # two-PM concurrent race is the domain test + the integration stage 12.3.)
    with use_caller(PM), pytest.raises(TmfApiError) as exc_info:
        claim_customer_project(_request("POST", path))
    assert exc_info.value.reason == "AlreadyClaimed"
    assert len(dsql.tables["project_assignment_history"]) == 1  # still one
    # The owner is unchanged (exactly one owner).
    assert dsql.tables["project_customer_project"][0]["owner_user_id"] == "user-pm"


def test_claim_staggered_loser_on_owned_project_is_409_already_claimed(
    dsql: Any, vp: Any
) -> None:
    """DEPLOY-09: a covering PM claiming a project already owned by another PM
    (the staggered loser that loads the owned row) gets 409 ``AlreadyClaimed``
    — not 403 — because claim always authorizes on the role-only
    ``UnassignedQueue`` permit with no ``targetOwner`` context."""
    _seed_two_pm_directory(dsql)
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner="user-pm")],
    )
    path = f"{BASE_PATH}/customerProject/{PROJECT_ID}/claim"
    with use_caller(PM2), pytest.raises(TmfApiError) as exc_info:
        claim_customer_project(_request("POST", path))
    exc = exc_info.value
    assert exc.kind.value == 409
    assert exc.reason == "AlreadyClaimed"
    # The Cedar decision is on the role-only queue permit — no targetOwner.
    assert len(vp.calls) == 1
    decision = vp.calls[0]
    assert decision["action"]["actionId"] == "manageProjectAssignment"
    assert decision["resource"]["entityType"] == "UnassignedQueue"
    assert "targetOwner" not in decision["context"]
    # Loser path: owner unchanged, no history row, no event.
    assert dsql.tables["project_customer_project"][0]["owner_user_id"] == "user-pm"
    assert not dsql.tables.get("project_assignment_history")


def test_claim_owner_reclaim_on_owned_project_is_409_already_claimed(
    dsql: Any, vp: Any
) -> None:
    """DEPLOY-09: the owner re-claiming their own project (already owned) is
    refused 409 ``AlreadyClaimed`` on the role-only ``UnassignedQueue`` permit
    with no ``targetOwner`` context."""
    _seed_pm_directory(dsql)
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner="user-pm")],
    )
    path = f"{BASE_PATH}/customerProject/{PROJECT_ID}/claim"
    with use_caller(PM), pytest.raises(TmfApiError) as exc_info:
        claim_customer_project(_request("POST", path))
    assert exc_info.value.kind.value == 409
    assert exc_info.value.reason == "AlreadyClaimed"
    decision = vp.calls[0]
    assert decision["resource"]["entityType"] == "UnassignedQueue"
    assert "targetOwner" not in decision["context"]
    assert dsql.tables["project_customer_project"][0]["owner_user_id"] == "user-pm"
    assert not dsql.tables.get("project_assignment_history")


def test_claim_non_covering_pm_on_owned_project_is_400_invalid_target(
    dsql: Any, vp: Any
) -> None:
    """DEPLOY-09: on an owned project the caller-coverage guard runs before the
    claim transaction — a PM who does not cover the customer gets 400
    ``InvalidTarget``, never 409 ``AlreadyClaimed`` and never 403."""
    _seed_pm_directory(dsql)
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, customer="c-2", owner="user-pm-other")],
    )
    path = f"{BASE_PATH}/customerProject/{PROJECT_ID}/claim"
    with use_caller(PM), pytest.raises(TmfApiError) as exc_info:
        claim_customer_project(_request("POST", path))
    assert exc_info.value.kind.value == 400
    assert exc_info.value.reason == "InvalidTarget"
    assert (
        dsql.tables["project_customer_project"][0]["owner_user_id"] == "user-pm-other"
    )
    assert not dsql.tables.get("project_assignment_history")


@pytest.mark.parametrize("caller", [PGM, ADMIN], ids=["programManager", "admin"])
def test_claim_queue_role_not_covering_pm_on_owned_project_is_400(
    dsql: Any, vp: Any, caller: Caller
) -> None:
    """DEPLOY-09: a PGM/admin who is not also an active covering PM passes the
    ``UnassignedQueue`` Cedar permit and then fails the caller-coverage guard —
    400 ``InvalidTarget`` on an owned project too (never 409, never 403)."""
    _seed_pm_directory(dsql)
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner="user-pm")],
    )
    path = f"{BASE_PATH}/customerProject/{PROJECT_ID}/claim"
    with use_caller(caller), pytest.raises(TmfApiError) as exc_info:
        claim_customer_project(_request("POST", path))
    assert exc_info.value.kind.value == 400
    assert exc_info.value.reason == "InvalidTarget"
    assert vp.calls[0]["resource"]["entityType"] == "UnassignedQueue"
    assert "targetOwner" not in vp.calls[0]["context"]
    assert dsql.tables["project_customer_project"][0]["owner_user_id"] == "user-pm"
    assert not dsql.tables.get("project_assignment_history")


@pytest.mark.parametrize("command", ["assign", "transfer"])
def test_non_owner_pm_assign_or_transfer_on_owned_project_still_403(
    dsql: Any, vp: Any, command: str
) -> None:
    """DEPLOY-09: assign/transfer keep the loaded-row pick — a non-owner PM on
    an owned row is decided on ``ProjectRecord`` (current owner as
    ``targetOwner``) and still refused 403."""
    _seed_two_pm_directory(dsql)
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner="user-pm")],
    )
    handler = (
        assign_customer_project if command == "assign" else transfer_customer_project
    )
    with use_caller(PM2), pytest.raises(TmfApiError) as exc_info:
        handler(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/{command}",
                body={"targetOwner": "user-pm2"},
            )
        )
    assert exc_info.value.kind.value == 403
    decision = vp.calls[0]
    assert decision["action"]["actionId"] == "manageProjectAssignment"
    assert decision["resource"]["entityType"] == "ProjectRecord"
    assert decision["context"]["targetOwner"] == {"string": "user-pm"}
    assert dsql.tables["project_customer_project"][0]["owner_user_id"] == "user-pm"
    assert not dsql.tables.get("project_assignment_history")


@pytest.mark.parametrize(
    "caller",
    [RO, OPS, ROLELESS],
    ids=["internalReadOnly", "orderOperations", "role-less"],
)
def test_claim_non_queue_role_on_owned_project_still_403(
    dsql: Any, vp: Any, caller: Caller
) -> None:
    """DEPLOY-09: claim on an owned row still authorizes on the role-only
    ``UnassignedQueue`` permit, so a caller without a queue role (and a
    role-less user) is refused 403 fail-closed."""
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner="user-pm")],
    )
    path = f"{BASE_PATH}/customerProject/{PROJECT_ID}/claim"
    with use_caller(caller), pytest.raises(TmfApiError) as exc_info:
        claim_customer_project(_request("POST", path))
    assert exc_info.value.kind.value == 403
    assert vp.calls[0]["resource"]["entityType"] == "UnassignedQueue"
    assert "targetOwner" not in vp.calls[0]["context"]


def test_claim_uncovered_caller_is_400_invalid_target(dsql: Any, vp: Any) -> None:
    _seed_pm_directory(dsql)
    # A project for a customer the PM does NOT cover (c-2).
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, customer="c-2", owner=None)],
    )
    with use_caller(PM), pytest.raises(TmfApiError) as exc_info:
        claim_customer_project(
            _request("POST", f"{BASE_PATH}/customerProject/{PROJECT_ID}/claim")
        )
    assert exc_info.value.reason == "InvalidTarget"
    # The owner is unchanged.
    assert dsql.tables["project_customer_project"][0]["owner_user_id"] is None


def test_assign_validates_target_coverage(dsql: Any, vp: Any) -> None:
    _seed_pm_directory(dsql)
    dsql.seed("project_customer_project", [_project_row(PROJECT_ID, owner=None)])
    # Assign to user-pm (covers c-1) — allowed.
    with use_caller(ADMIN):
        resp = assign_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/assign",
                body={"targetOwner": "user-pm"},
            )
        )
    assert resp.status == 200
    assert resp.body["ownerUserId"] == "user-pm"


def test_transfer_on_closed_project_is_409(dsql: Any, vp: Any) -> None:
    _seed_pm_directory(dsql)
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner="user-pm", state="closed")],
    )
    with use_caller(PM), pytest.raises(TmfApiError) as exc_info:
        transfer_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/transfer",
                body={"targetOwner": "user-pm2"},
            )
        )
    assert exc_info.value.reason == "ProjectClosed"


def test_ready_gate_refuses_naming_open_items(dsql: Any, vp: Any) -> None:
    _seed_pm_directory(dsql)
    dsql.seed("project_customer_project", [_project_row(PROJECT_ID, owner="user-pm")])
    dsql.seed(
        "project_checklist",
        [
            {
                "id": "cl-1",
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
                "id": "ci-1",
                "project_checklist_id": "cl-1",
                "template_item_id": None,
                "item_key": None,
                "label": "Confirm access",
                "mandatory": True,
                "state": "open",
                "assigned_to_user_id": None,
                "completed_by_user_id": None,
                "completed_at": None,
                "created_at": NOW,
            }
        ],
    )
    with use_caller(PM), pytest.raises(TmfApiError) as exc_info:
        mark_project_ready_for_execution(
            _request(
                "POST", f"{BASE_PATH}/customerProject/{PROJECT_ID}/readyForExecution"
            )
        )
    exc = exc_info.value
    assert exc.reason == "OpenMandatoryChecklistItems"
    # The refusal names the open item.
    assert exc.extra is not None
    assert exc.extra["openItems"][0]["id"] == "ci-1"
    assert exc.extra["openItems"][0]["label"] == "Confirm access"
    # The readiness state is unchanged.
    assert (
        dsql.tables["project_customer_project"][0]["execution_readiness"] == "pending"
    )


def test_ready_gate_passes_when_mandatory_complete(dsql: Any, vp: Any) -> None:
    _seed_pm_directory(dsql)
    dsql.seed("project_customer_project", [_project_row(PROJECT_ID, owner="user-pm")])
    dsql.seed(
        "project_checklist",
        [
            {
                "id": "cl-1",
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
                "id": "ci-1",
                "project_checklist_id": "cl-1",
                "template_item_id": None,
                "item_key": None,
                "label": "Done",
                "mandatory": True,
                "state": "complete",
                "assigned_to_user_id": None,
                "completed_by_user_id": "user-pm",
                "completed_at": NOW,
                "created_at": NOW,
            }
        ],
    )
    with use_caller(PM):
        resp = mark_project_ready_for_execution(
            _request(
                "POST", f"{BASE_PATH}/customerProject/{PROJECT_ID}/readyForExecution"
            )
        )
    assert resp.status == 200
    assert resp.body["executionReadiness"] == "ready"


def test_rule_create_audits_and_is_scoped(dsql: Any, vp: Any) -> None:
    _seed_pm_directory(dsql)
    with use_caller(ADMIN):
        resp = create_project_assignment_rule(
            _request(
                "POST",
                f"{BASE_PATH}/projectAssignmentRule",
                body={
                    "priority": 10,
                    "customerExternalId": CUSTOMER,
                    "targetUserId": "user-pm",
                },
            )
        )
    assert resp.status == 201
    assert resp.body["customerExternalId"] == CUSTOMER
    # One rule.create audit row (TM-5).
    audits = [
        a
        for a in dsql.tables.get("identity_audit_entry", [])
        if a.get("action") == "rule.create"
    ]
    assert len(audits) == 1


def test_rule_duplicate_priority_is_409(dsql: Any, vp: Any) -> None:
    _seed_pm_directory(dsql)
    body = {
        "priority": 10,
        "customerExternalId": CUSTOMER,
        "targetUserId": "user-pm",
    }
    with use_caller(ADMIN):
        create_project_assignment_rule(
            _request("POST", f"{BASE_PATH}/projectAssignmentRule", body=body)
        )
        # The fake raises UniqueViolation on a duplicate priority.
        dsql._unique_violation_on = "INSERT INTO project_assignment_rule"
        with pytest.raises(TmfApiError) as exc_info:
            create_project_assignment_rule(
                _request("POST", f"{BASE_PATH}/projectAssignmentRule", body=body)
            )
    assert exc_info.value.kind.value == 409


# --------------------------------------------------------------------------
# CR-1 / TM-3 — PATCH rule authorization covers the merged (resulting) rule
# --------------------------------------------------------------------------

RULE_ID = "d4e5f6a7-0000-4000-8000-000000000001"


def _rule_row(
    rule_id: str = RULE_ID,
    *,
    priority: int = 10,
    customer: str = CUSTOMER,
    target: str | None = "user-pm",
    target_group: str | None = None,
    active: bool = True,
) -> dict[str, Any]:
    return {
        "id": rule_id,
        "priority": priority,
        "customer_external_id": customer,
        "target_user_id": target,
        "target_group_id": target_group,
        "active": active,
        "created_at": NOW,
        "updated_at": NOW,
    }


def _seed_pgm_directory(conn: Any) -> None:
    """pgm-1 supervises user-pm (who covers c-1) only; user-pm2 covers c-2 and
    is NOT supervised."""
    conn.seed(
        "identity_user",
        [
            {"user_id": "user-pgm", "status": "active"},
            {"user_id": "user-pm", "status": "active"},
            {"user_id": "user-pm2", "status": "active"},
        ],
    )
    conn.seed("identity_role", [{"id": "role-pm", "name": "customerProjectManager"}])
    conn.seed(
        "identity_customer_assignment",
        [{"user_id": "user-pm2", "customer_key": "c-2"}],
    )
    # user-pm → c-1 comes from the dsql fixture.
    conn.seed(
        "identity_program_assignment",
        [
            {
                "id": "pa-1",
                "program_manager_user_id": "user-pgm",
                "project_manager_user_id": "user-pm",
                "assigned_at": NOW,
            }
        ],
    )


@pytest.mark.parametrize(
    "patch_body",
    [
        {"customerExternalId": "c-2", "targetUserId": "user-pm2"},
        {"targetUserId": "user-pm2"},
    ],
    ids=["out-of-scope-customer-and-target", "unsupervised-target"],
)
def test_rule_patch_out_of_pgm_scope_is_403_unchanged(
    dsql: Any, vp: Any, patch_body: dict[str, Any]
) -> None:
    """CR-1 (TM-3): a PGM cannot PATCH an in-scope rule into an out-of-scope
    customer/unsupervised target — the merged rule is authorized before any
    write; 403, row unchanged, no rule.update audit row."""
    _seed_pgm_directory(dsql)
    dsql.seed("project_assignment_rule", [_rule_row()])
    with use_caller(PGM), pytest.raises(TmfApiError) as exc_info:
        patch_project_assignment_rule(
            _request(
                "PATCH",
                f"{BASE_PATH}/projectAssignmentRule/{RULE_ID}",
                body=patch_body,
            )
        )
    assert exc_info.value.kind.value == 403
    row = dsql.tables["project_assignment_rule"][0]
    assert row["customer_external_id"] == CUSTOMER
    assert row["target_user_id"] == "user-pm"
    assert not any(
        entry.get("action") == "rule.update"
        for entry in dsql.tables.get("identity_audit_entry", [])
    )


def test_rule_patch_in_pgm_scope_is_200_audited(dsql: Any, vp: Any) -> None:
    """The positive leg: a PGM PATCH within its oversight scope succeeds and is
    audited (rule.update in the same transaction)."""
    _seed_pgm_directory(dsql)
    dsql.seed("project_assignment_rule", [_rule_row()])
    with use_caller(PGM):
        resp = patch_project_assignment_rule(
            _request(
                "PATCH",
                f"{BASE_PATH}/projectAssignmentRule/{RULE_ID}",
                body={"priority": 20, "active": False},
            )
        )
    assert resp.status == 200
    assert resp.body["priority"] == 20
    assert resp.body["active"] is False
    assert any(
        entry.get("action") == "rule.update"
        for entry in dsql.tables.get("identity_audit_entry", [])
    )


@pytest.mark.parametrize(
    "patch_body",
    [{"customerExternalId": ""}, {"targetUserId": "   "}],
    ids=["empty-customer", "blank-target"],
)
def test_rule_patch_empty_merged_values_is_400_unchanged(
    dsql: Any, vp: Any, patch_body: dict[str, Any]
) -> None:
    """CR-1 (contract ProjectAssignmentRulePatch minLength 1): a merged empty
    customerExternalId / targetUserId is refused 400 InvalidInput with the rule
    unchanged and no audit row."""
    dsql.seed("project_assignment_rule", [_rule_row()])
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        patch_project_assignment_rule(
            _request(
                "PATCH",
                f"{BASE_PATH}/projectAssignmentRule/{RULE_ID}",
                body=patch_body,
            )
        )
    assert exc_info.value.kind.value == 400
    assert exc_info.value.reason == "InvalidInput"
    row = dsql.tables["project_assignment_rule"][0]
    assert row["customer_external_id"] == CUSTOMER
    assert row["target_user_id"] == "user-pm"
    assert not any(
        entry.get("action") == "rule.update"
        for entry in dsql.tables.get("identity_audit_entry", [])
    )


# --------------------------------------------------------------------------
# assign-projects-through-user-groups (task 4.3): the ownership commands,
# the row-derived Cedar decisions (ISS-1), the refusal-message selection
# (ADV-1/ADV-7), idempotency, the group-queue read, the eligible-target read
# and the rule CRUD with group targets.
# --------------------------------------------------------------------------

#: The eligible-target read fixtures (valid UUIDs — the handler resolves the
#: scope id before loading the row).
AT_PROJECT_ID = "b1c2d3e4-0000-4000-8000-000000000010"
AT_OWNED_ID = "b1c2d3e4-0000-4000-8000-000000000011"
AT_GROUP_OWNED_ID = "b1c2d3e4-0000-4000-8000-000000000012"
AT_TASK_ID = "c3d4e5f6-0000-4000-8000-000000000011"
AT_TASK_GROUP_ID = "c3d4e5f6-0000-4000-8000-000000000012"
UNKNOWN_PROJECT_ID = "b1c2d3e4-0000-4000-8000-000000000999"
UNKNOWN_TASK_ID = "c3d4e5f6-0000-4000-8000-000000000999"
#: The group-queue read fixtures.
QUEUE_A = "b1c2d3e4-0000-4000-8000-000000000021"
QUEUE_B = "b1c2d3e4-0000-4000-8000-000000000022"
QUEUE_C = "b1c2d3e4-0000-4000-8000-000000000023"

CALLER_EPM1 = Caller(kind="user", subject="e-pm1", roles=("customerProjectManager",))
CALLER_EPM2 = Caller(kind="user", subject="e-pm2", roles=("customerProjectManager",))
CALLER_EOTHER = Caller(
    kind="user", subject="e-other", roles=("customerProjectManager",)
)
CALLER_EGROUP_ADMIN = Caller(
    kind="user", subject="e-gadmin", roles=("customerProjectManager",)
)
CALLER_EGROUP_ADMIN2 = Caller(
    kind="user", subject="e-gadmin2", roles=("customerProjectManager",)
)


def _seed_role(conn: Any) -> None:
    if not conn.tables.get("identity_role"):
        conn.seed(
            "identity_role", [{"id": PM_ROLE_ID, "name": "customerProjectManager"}]
        )


def _seed_user(
    conn: Any,
    user_id: str,
    *,
    email: str | None = None,
    display_name: str | None = None,
    active: bool = True,
    pm: bool = True,
    customers: tuple[str, ...] = (),
) -> None:
    """Seed one identity-directory user (active or disabled, PM role or not,
    optional direct customer assignments)."""
    _seed_role(conn)
    conn.seed_identity_user(
        user_id,
        email=email,
        display_name=display_name,
        status="active" if active else "disabled",
    )
    if pm:
        conn.seed("identity_user_role", [{"user_id": user_id, "role_id": PM_ROLE_ID}])
    for customer in customers:
        conn.seed(
            "identity_customer_assignment",
            [{"user_id": user_id, "customer_key": customer}],
        )


def _seed_group(
    conn: Any,
    group_id: str = GROUP_ID,
    *,
    name: str = GROUP_NAME,
    customers: tuple[str, ...] = (CUSTOMER,),
    members: tuple[str, ...] = (),
    admins: tuple[str, ...] = (),
) -> None:
    conn.seed_user_group(group_id, name)
    for customer in customers:
        conn.seed_user_group_customer(group_id, customer)
    for member in members:
        conn.seed_user_group_member(group_id, member)
    for admin in admins:
        conn.seed_user_group_admin(group_id, admin)


def _seed_target_users(conn: Any) -> None:
    """The eligible-target users: ``e-pm1`` covers c-1 directly with no group;
    ``e-pm2`` covers c-1 only through the group seeded by the test; ``e-nocover``
    covers c-2 only; ``e-ops`` holds no role; ``e-inactive`` is deactivated."""
    _seed_user(conn, "e-pm1", email="pm-1@example.internal", customers=(CUSTOMER,))
    _seed_user(conn, "e-pm2", email="pm-2@example.internal")
    _seed_user(conn, "e-nocover", email="nocover@example.internal", customers=("c-2",))
    _seed_user(
        conn, "e-ops", email="ops@example.internal", pm=False, customers=(CUSTOMER,)
    )
    _seed_user(
        conn,
        "e-inactive",
        email="inactive@example.internal",
        active=False,
        customers=(CUSTOMER,),
    )


def _task_row(
    task_id: str, project_id: str, *, owner: str | None = None, status: str = "open"
) -> dict[str, Any]:
    return {
        "id": task_id,
        "customer_project_id": project_id,
        "site_id": None,
        "title": "Survey",
        "description": None,
        "owner": owner,
        "status": status,
        "due_date": None,
        "transitions": [],
        "created_by": "user-pm",
        "created_at": NOW,
        "updated_at": NOW,
    }


def _history(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get("project_assignment_history", []))


def _outbox(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get("project_outbox", []))


def _assignment_bodies(publisher: Any) -> list[dict[str, Any]]:
    return [payload["data"]["event"]["assignment"] for payload in publisher.published]


def _handler_call(
    handler: Any,
    method: str,
    path: str,
    *,
    body: Any = None,
    key: str | None = "k-1",
) -> dict[str, Any]:
    headers = {"Idempotency-Key": key} if key is not None else {}
    return handler(
        make_api_event(method=method, path=path, headers=headers, body=body), None
    )


def _response_body(response: dict[str, Any]) -> Any:
    return json.loads(response["body"])


# -- boundary validation ----------------------------------------------------


@pytest.mark.parametrize("command", ["assign", "transfer"])
@pytest.mark.parametrize(
    "body,message",
    [
        ({}, "Exactly one of targetOwner or targetGroupId is required"),
        (
            {"targetOwner": "user-pm", "targetGroupId": GROUP_ID},
            "Exactly one of targetOwner or targetGroupId is required",
        ),
        ({"targetGroupId": "not-a-uuid"}, "targetGroupId must be a UUID"),
        ({"targetOwner": "   "}, "targetOwner must not be empty"),
    ],
    ids=["neither", "both", "non-uuid-group", "blank-owner"],
)
def test_assignment_command_boundary_validation(
    dsql: Any, vp: Any, command: str, body: dict[str, Any], message: str
) -> None:
    """Boundary validation runs before the load and the Cedar decision: both or
    neither target, a blank target and a non-UUID ``targetGroupId`` are a 400
    ``InvalidInput`` with the exact wording; nothing is written or decided."""
    dsql.seed("project_customer_project", [_project_row(PROJECT_ID)])
    handler = (
        assign_customer_project if command == "assign" else transfer_customer_project
    )
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        handler(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/{command}",
                body=body,
            )
        )
    exc = exc_info.value
    assert exc.kind.value == 400
    assert exc.reason == "InvalidInput"
    assert exc.message == message
    assert vp.calls == []
    row = dsql.tables["project_customer_project"][0]
    assert row["owner_user_id"] is None
    assert row["owner_group_id"] is None
    assert _history(dsql) == []
    assert _outbox(dsql) == []


def test_assignment_command_rejects_an_unknown_body_key(dsql: Any) -> None:
    """The command body is closed (``extra="forbid"``): an unknown key is a 400
    ``InvalidInput`` before any decision."""
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        assign_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/assign",
                body={"targetOwner": "user-pm", "unexpected": True},
            )
        )
    assert exc_info.value.kind.value == 400
    assert exc_info.value.reason == "InvalidInput"


# -- claim from a group's queue (ISS-1) --------------------------------------


def test_member_claims_group_owned_project_is_200_and_clears_group(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    """A member of the owning group claims a queued project: 200, the group
    owner is cleared, the person owner is set, one history row and one event."""
    _seed_group(dsql, members=("user-pm2",))
    _seed_user(dsql, "user-pm2", email="pm-2@example.internal")
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner_group=GROUP_ID)],
    )
    path = f"{BASE_PATH}/customerProject/{PROJECT_ID}/claim"
    with use_caller(PM2):
        resp = claim_customer_project(_request("POST", path))
    assert resp.status == 200
    body = resp.body
    assert body["ownerUserId"] == "user-pm2"
    assert body.get("ownerGroupId") is None
    assert "ownerGroupName" not in body
    assert body["ownerDisplayName"] == "pm-2@example.internal"
    decision = vp.calls[0]
    assert len(vp.calls) == 1
    assert decision["action"]["actionId"] == "manageProjectAssignment"
    assert decision["resource"]["entityType"] == "GroupQueue"
    assert decision["context"]["targetGroup"] == {"string": GROUP_ID}
    assert decision["context"]["memberGroups"] == {"set": [{"string": GROUP_ID}]}
    assert "targetUserGroups" not in decision["context"]
    assert "targetOwner" not in decision["context"]
    assert "administeredGroups" not in decision["context"]
    row = dsql.tables["project_customer_project"][0]
    assert row["owner_user_id"] == "user-pm2"
    assert row["owner_group_id"] is None
    history = _history(dsql)
    assert len(history) == 1
    assert history[0]["mode"] == "claim"
    assert history[0]["previous_owner_user_id"] is None
    assert history[0]["previous_owner_group_id"] == GROUP_ID
    assert history[0]["owner_user_id"] == "user-pm2"
    assert history[0]["owner_group_id"] is None
    assert history[0]["actor_user_id"] == "user-pm2"
    assert len(_outbox(dsql)) == 1
    events_published = _assignment_bodies(publisher)
    assert len(events_published) == 1
    assert events_published[0]["mode"] == "claim"
    assert events_published[0]["ownerUserId"] == "user-pm2"
    assert events_published[0]["ownerGroupId"] is None
    assert events_published[0]["previousOwnerGroupId"] == GROUP_ID


def test_non_member_covering_pm_claiming_group_owned_project_is_403_adv1_adv7(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    """ISS-1 + ADV-1 + ADV-7: a covering PM who is not a member of the owning
    group is refused 403 before the transaction. The message names the failing
    condition without identifying the group (no group name, no group id), the
    owner is unchanged and no history/outbox row or event exists."""
    _seed_group(dsql, members=("user-pm2",))
    _seed_user(dsql, "user-pm3", email="pm-3@example.internal", customers=(CUSTOMER,))
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner_group=GROUP_ID)],
    )
    path = f"{BASE_PATH}/customerProject/{PROJECT_ID}/claim"
    with use_caller(PM3), pytest.raises(TmfApiError) as exc_info:
        claim_customer_project(_request("POST", path))
    exc = exc_info.value
    assert exc.kind.value == 403
    assert exc.reason == "Forbidden"
    assert exc.message == (
        f"Caller is not a member of the user group that owns project '{PROJECT_ID}'"
    )
    assert GROUP_NAME not in exc.message
    assert GROUP_ID not in exc.message
    decision = vp.calls[0]
    assert len(vp.calls) == 1
    assert decision["resource"]["entityType"] == "GroupQueue"
    assert decision["context"]["targetGroup"] == {"string": GROUP_ID}
    assert decision["context"]["memberGroups"] == {"set": []}
    assert "targetUserGroups" not in decision["context"]
    assert "targetOwner" not in decision["context"]
    row = dsql.tables["project_customer_project"][0]
    assert row["owner_user_id"] is None
    assert row["owner_group_id"] == GROUP_ID
    assert _history(dsql) == []
    assert _outbox(dsql) == []
    assert publisher.published == []


def test_group_admin_who_is_not_a_member_claiming_is_403(dsql: Any, vp: Any) -> None:
    """A group administrator who is not a member cannot claim from the group's
    queue; the refusal never names the group and changes nothing."""
    _seed_group(dsql, admins=("user-pm1",))
    _seed_user(dsql, "user-pm1", customers=(CUSTOMER,))
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner_group=GROUP_ID)],
    )
    path = f"{BASE_PATH}/customerProject/{PROJECT_ID}/claim"
    with use_caller(PM1), pytest.raises(TmfApiError) as exc_info:
        claim_customer_project(_request("POST", path))
    exc = exc_info.value
    assert exc.kind.value == 403
    assert exc.message == (
        f"Caller is not a member of the user group that owns project '{PROJECT_ID}'"
    )
    assert GROUP_NAME not in exc.message
    assert "administeredGroups" not in vp.calls[0]["context"]
    assert vp.calls[0]["context"]["memberGroups"] == {"set": []}
    assert dsql.tables["project_customer_project"][0]["owner_group_id"] == GROUP_ID
    assert _history(dsql) == []
    assert _outbox(dsql) == []


def test_group_member_claiming_without_coverage_is_400_naming_customer(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    """A member of the owning group who does not cover the project's customer
    (direct ∪ group) passes Cedar and is refused 400 naming the customer; the
    project still waits in the group's queue."""
    _seed_group(dsql, customers=("c-2",), members=("user-pm3",))
    _seed_user(dsql, "user-pm3", email="pm-3@example.internal")
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, customer=CUSTOMER, owner_group=GROUP_ID)],
    )
    path = f"{BASE_PATH}/customerProject/{PROJECT_ID}/claim"
    with use_caller(PM3), pytest.raises(TmfApiError) as exc_info:
        claim_customer_project(_request("POST", path))
    exc = exc_info.value
    assert exc.kind.value == 400
    assert exc.reason == "InvalidTarget"
    assert exc.message == f"User 'user-pm3' does not cover customer '{CUSTOMER}'"
    assert vp.calls[0]["resource"]["entityType"] == "GroupQueue"
    row = dsql.tables["project_customer_project"][0]
    assert row["owner_group_id"] == GROUP_ID
    assert row["owner_user_id"] is None
    assert _history(dsql) == []
    assert _outbox(dsql) == []
    assert publisher.published == []


def test_two_members_claiming_group_project_resolve_one_200_one_409(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    """Two members of the owning group claim in turn: the first wins (200), the
    second — loading the now person-owned row, decided on the role-only queue
    permit — matches 0 rows and gets 409 ``AlreadyClaimed``."""
    _seed_group(dsql, members=("user-pm2", "user-pm3"))
    _seed_user(dsql, "user-pm2", email="pm-2@example.internal")
    _seed_user(dsql, "user-pm3", email="pm-3@example.internal")
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner_group=GROUP_ID)],
    )
    path = f"{BASE_PATH}/customerProject/{PROJECT_ID}/claim"
    with use_caller(PM2):
        resp = claim_customer_project(_request("POST", path))
    assert resp.status == 200
    with use_caller(PM3), pytest.raises(TmfApiError) as exc_info:
        claim_customer_project(_request("POST", path))
    exc = exc_info.value
    assert exc.kind.value == 409
    assert exc.reason == "AlreadyClaimed"
    assert exc.message == f"Project '{PROJECT_ID}' is already owned"
    assert vp.calls[0]["resource"]["entityType"] == "GroupQueue"
    assert vp.calls[1]["resource"]["entityType"] == "UnassignedQueue"
    row = dsql.tables["project_customer_project"][0]
    assert row["owner_user_id"] == "user-pm2"
    assert row["owner_group_id"] is None
    assert len(_history(dsql)) == 1
    assert len(_outbox(dsql)) == 1
    assert len(publisher.published) == 1


def test_claim_on_unassigned_project_uses_role_only_queue_decision(
    dsql: Any, vp: Any
) -> None:
    """An unassigned claim keeps the delivered role-only ``UnassignedQueue``
    decision with no opt-in group context keys."""
    _seed_pm_directory(dsql)
    dsql.seed("project_customer_project", [_project_row(PROJECT_ID)])
    with use_caller(PM):
        resp = claim_customer_project(
            _request("POST", f"{BASE_PATH}/customerProject/{PROJECT_ID}/claim")
        )
    assert resp.status == 200
    assert vp.context_keys() == ["assignedCustomers", "targetCustomer"]
    assert vp.calls[0]["resource"]["entityType"] == "UnassignedQueue"


def test_claim_directory_failure_is_503_fail_closed(dsql: Any) -> None:
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner_group=GROUP_ID)],
    )
    dsql._fail_on = "SELECT group_id FROM identity_user_group_member"
    with use_caller(PM2), pytest.raises(TmfApiError) as exc_info:
        claim_customer_project(
            _request("POST", f"{BASE_PATH}/customerProject/{PROJECT_ID}/claim")
        )
    exc = exc_info.value
    assert exc.kind.value == 503
    assert exc.reason == "ServiceUnavailable"
    assert exc.message == "The identity directory is unreachable"
    assert dsql.tables["project_customer_project"][0]["owner_group_id"] == GROUP_ID
    assert _history(dsql) == []


# -- assign / transfer: platform admin ---------------------------------------


def test_admin_assigns_unassigned_project_to_group_is_200(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    _seed_group(dsql)
    dsql.seed("project_customer_project", [_project_row(PROJECT_ID)])
    with use_caller(ADMIN):
        resp = assign_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/assign",
                body={"targetGroupId": GROUP_ID},
            )
        )
    assert resp.status == 200
    body = resp.body
    assert body["ownerGroupId"] == GROUP_ID
    assert body["ownerGroupName"] == GROUP_NAME
    assert body["ownerDisplayName"] == GROUP_NAME
    assert body["ownerUserId"] is None
    decision = vp.calls[0]
    assert len(vp.calls) == 1
    assert decision["action"]["actionId"] == "manageProjectAssignment"
    assert decision["resource"]["entityType"] == "GroupTarget"
    assert "targetGroup" not in decision["context"]
    assert "memberGroups" not in decision["context"]
    assert "targetUserGroups" not in decision["context"]
    row = dsql.tables["project_customer_project"][0]
    assert row["owner_group_id"] == GROUP_ID
    assert row["owner_user_id"] is None
    history = _history(dsql)
    assert len(history) == 1
    assert history[0]["mode"] == "assign"
    assert history[0]["previous_owner_user_id"] is None
    assert history[0]["previous_owner_group_id"] is None
    assert history[0]["owner_user_id"] is None
    assert history[0]["owner_group_id"] == GROUP_ID
    assert history[0]["actor_user_id"] == "user-admin"
    assert len(_outbox(dsql)) == 1
    events_published = _assignment_bodies(publisher)
    assert len(events_published) == 1
    assert events_published[0]["mode"] == "assign"
    assert events_published[0]["ownerGroupId"] == GROUP_ID
    assert events_published[0]["ownerUserId"] is None


def test_admin_assigns_group_owned_project_to_eligible_person_is_200(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    """Assigning a group-owned project to an eligible person clears the group
    owner; the group-owned row decides on ``GroupQueue`` with the four context
    sets present (the admin rides ``adminFullAccess``)."""
    _seed_group(dsql)
    _seed_pm_directory(dsql)
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner_group=GROUP_ID)],
    )
    with use_caller(ADMIN):
        resp = assign_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/assign",
                body={"targetOwner": "user-pm"},
            )
        )
    assert resp.status == 200
    body = resp.body
    assert body["ownerUserId"] == "user-pm"
    assert body.get("ownerGroupId") is None
    assert body["ownerDisplayName"] == "user-pm"
    decision = vp.calls[0]
    assert decision["resource"]["entityType"] == "GroupQueue"
    assert decision["context"]["targetGroup"] == {"string": GROUP_ID}
    assert decision["context"]["memberGroups"] == {"set": []}
    assert decision["context"]["administeredGroups"] == {"set": []}
    assert decision["context"]["targetUserGroups"] == {"set": []}
    assert "targetOwner" not in decision["context"]
    row = dsql.tables["project_customer_project"][0]
    assert row["owner_user_id"] == "user-pm"
    assert row["owner_group_id"] is None
    history = _history(dsql)
    assert history[0]["previous_owner_group_id"] == GROUP_ID
    assert history[0]["previous_owner_user_id"] is None
    assert history[0]["owner_user_id"] == "user-pm"
    assert history[0]["owner_group_id"] is None
    assert history[0]["mode"] == "assign"
    events_published = _assignment_bodies(publisher)
    assert events_published[0]["previousOwnerGroupId"] == GROUP_ID
    assert events_published[0]["ownerUserId"] == "user-pm"


def test_admin_reassigns_group_owned_project_between_groups_is_200(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    _seed_group(dsql, GROUP_ID, name=GROUP_NAME)
    _seed_group(dsql, GROUP2_ID, name=GROUP2_NAME, customers=("c-2",))
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner_group=GROUP_ID)],
    )
    with use_caller(ADMIN):
        resp = assign_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/assign",
                body={"targetGroupId": GROUP2_ID},
            )
        )
    assert resp.status == 200
    assert resp.body["ownerGroupId"] == GROUP2_ID
    assert resp.body["ownerGroupName"] == GROUP2_NAME
    assert resp.body["ownerDisplayName"] == GROUP2_NAME
    history = _history(dsql)[0]
    assert history["previous_owner_group_id"] == GROUP_ID
    assert history["owner_group_id"] == GROUP2_ID
    events_published = _assignment_bodies(publisher)
    assert events_published[0]["previousOwnerGroupId"] == GROUP_ID
    assert events_published[0]["ownerGroupId"] == GROUP2_ID
    assert events_published[0]["mode"] == "assign"


def test_admin_assigns_themselves_when_eligible_is_200(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    _seed_user(
        dsql, "user-admin", email="admin@example.internal", customers=(CUSTOMER,)
    )
    dsql.seed("project_customer_project", [_project_row(PROJECT_ID)])
    with use_caller(ADMIN_PM):
        resp = assign_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/assign",
                body={"targetOwner": "user-admin"},
            )
        )
    assert resp.status == 200
    assert resp.body["ownerUserId"] == "user-admin"
    assert resp.body["ownerDisplayName"] == "admin@example.internal"
    assert len(_history(dsql)) == 1
    assert len(_outbox(dsql)) == 1


def test_admin_assigning_themselves_without_pm_role_is_400_naming_condition(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    _seed_user(dsql, "user-admin", pm=False, customers=(CUSTOMER,))
    dsql.seed("project_customer_project", [_project_row(PROJECT_ID)])
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        assign_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/assign",
                body={"targetOwner": "user-admin"},
            )
        )
    exc = exc_info.value
    assert exc.kind.value == 400
    assert exc.reason == "InvalidTarget"
    assert exc.message == "User 'user-admin' does not hold the project-manager role"
    assert dsql.tables["project_customer_project"][0]["owner_user_id"] is None
    assert _history(dsql) == []
    assert _outbox(dsql) == []
    assert publisher.published == []


@pytest.mark.parametrize(
    "user_id,active,pm,customers,message",
    [
        ("u-9", False, True, (CUSTOMER,), "User 'u-9' is not active"),
        (
            "ops-1",
            True,
            False,
            (CUSTOMER,),
            "User 'ops-1' does not hold the project-manager role",
        ),
        (
            "pm-2",
            True,
            True,
            ("c-2",),
            f"User 'pm-2' does not cover customer '{CUSTOMER}'",
        ),
    ],
    ids=["inactive", "no-role", "no-coverage"],
)
def test_admin_assign_invalid_person_target_is_400_naming_condition(
    dsql: Any,
    vp: Any,
    publisher: Any,
    user_id: str,
    active: bool,
    pm: bool,
    customers: tuple[str, ...],
    message: str,
) -> None:
    _seed_user(dsql, user_id, active=active, pm=pm, customers=customers)
    dsql.seed("project_customer_project", [_project_row(PROJECT_ID)])
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        assign_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/assign",
                body={"targetOwner": user_id},
            )
        )
    exc = exc_info.value
    assert exc.kind.value == 400
    assert exc.reason == "InvalidTarget"
    assert exc.message == message
    assert dsql.tables["project_customer_project"][0]["owner_user_id"] is None
    assert _history(dsql) == []
    assert _outbox(dsql) == []
    assert publisher.published == []


def test_unknown_group_target_is_400_invalid_target(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    dsql.seed("project_customer_project", [_project_row(PROJECT_ID)])
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        assign_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/assign",
                body={"targetGroupId": UNKNOWN_GROUP_ID},
            )
        )
    exc = exc_info.value
    assert exc.kind.value == 400
    assert exc.reason == "InvalidTarget"
    assert exc.message == f"User group '{UNKNOWN_GROUP_ID}' does not exist"
    assert vp.calls[0]["resource"]["entityType"] == "GroupTarget"
    row = dsql.tables["project_customer_project"][0]
    assert row["owner_user_id"] is None
    assert row["owner_group_id"] is None
    assert _history(dsql) == []
    assert _outbox(dsql) == []
    assert publisher.published == []


# -- assign / transfer: group admin ------------------------------------------


def test_group_admin_assigns_member_is_200_with_group_context(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    _seed_group(dsql, admins=("user-pm1",), members=("user-pm2",))
    _seed_user(dsql, "user-pm1")
    _seed_user(dsql, "user-pm2", email="pm-2@example.internal", customers=(CUSTOMER,))
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner_group=GROUP_ID)],
    )
    with use_caller(PM1):
        resp = assign_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/assign",
                body={"targetOwner": "user-pm2"},
            )
        )
    assert resp.status == 200
    body = resp.body
    assert body["ownerUserId"] == "user-pm2"
    assert body["ownerDisplayName"] == "pm-2@example.internal"
    assert body.get("ownerGroupId") is None
    decision = vp.calls[0]
    assert decision["resource"]["entityType"] == "GroupQueue"
    assert decision["context"]["targetGroup"] == {"string": GROUP_ID}
    assert decision["context"]["memberGroups"] == {"set": []}
    assert decision["context"]["administeredGroups"] == {"set": [{"string": GROUP_ID}]}
    assert decision["context"]["targetUserGroups"] == {"set": [{"string": GROUP_ID}]}
    assert "targetOwner" not in decision["context"]
    history = _history(dsql)[0]
    assert history["mode"] == "assign"
    assert history["actor_user_id"] == "user-pm1"
    assert history["previous_owner_group_id"] == GROUP_ID
    assert history["owner_user_id"] == "user-pm2"
    assert history["owner_group_id"] is None
    events_published = _assignment_bodies(publisher)
    assert events_published[0]["ownerUserId"] == "user-pm2"
    assert events_published[0]["actorUserId"] == "user-pm1"
    assert events_published[0]["previousOwnerGroupId"] == GROUP_ID


def test_group_admin_assigning_non_member_is_403_naming_group(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    _seed_group(dsql, admins=("user-pm1",), members=("user-pm2",))
    _seed_user(dsql, "user-pm1")
    _seed_user(dsql, "user-pm3", customers=(CUSTOMER,))
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner_group=GROUP_ID)],
    )
    with use_caller(PM1), pytest.raises(TmfApiError) as exc_info:
        assign_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/assign",
                body={"targetOwner": "user-pm3"},
            )
        )
    exc = exc_info.value
    assert exc.kind.value == 403
    assert exc.reason == "Forbidden"
    assert exc.message == (
        f"User 'user-pm3' is not a member of user group '{GROUP_NAME}'"
    )
    assert dsql.tables["project_customer_project"][0]["owner_group_id"] == GROUP_ID
    assert _history(dsql) == []
    assert _outbox(dsql) == []
    assert publisher.published == []


def test_group_admin_assigning_outside_groups_is_403_naming_condition(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    _seed_group(
        dsql, GROUP_ID, name=GROUP_NAME, admins=("user-pm1",), members=("user-pm2",)
    )
    _seed_group(dsql, GROUP2_ID, name=GROUP2_NAME, customers=("c-2",))
    _seed_user(dsql, "user-pm1")
    _seed_user(dsql, "user-pm2", customers=(CUSTOMER,))
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner_group=GROUP2_ID)],
    )
    with use_caller(PM1), pytest.raises(TmfApiError) as exc_info:
        assign_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/assign",
                body={"targetOwner": "user-pm2"},
            )
        )
    exc = exc_info.value
    assert exc.kind.value == 403
    assert exc.message == (
        f"Project '{PROJECT_ID}' is not in the queue of a user group "
        "'user-pm1' administers"
    )
    assert dsql.tables["project_customer_project"][0]["owner_group_id"] == GROUP2_ID
    assert _history(dsql) == []
    assert _outbox(dsql) == []
    assert publisher.published == []


def test_group_admin_assigning_person_owned_project_is_403_naming_condition(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    _seed_group(dsql, admins=("user-pm1",), members=("user-pm2",))
    _seed_user(dsql, "user-pm1")
    _seed_user(dsql, "user-pm2", customers=(CUSTOMER,))
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner="user-pm")],
    )
    with use_caller(PM1), pytest.raises(TmfApiError) as exc_info:
        assign_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/assign",
                body={"targetOwner": "user-pm2"},
            )
        )
    exc = exc_info.value
    assert exc.kind.value == 403
    assert exc.message == (
        f"Project '{PROJECT_ID}' is owned by a person, not by a user group "
        "'user-pm1' administers"
    )
    decision = vp.calls[0]
    assert decision["resource"]["entityType"] == "ProjectRecord"
    assert decision["context"]["targetOwner"] == {"string": "user-pm"}
    assert "targetGroup" not in decision["context"]
    assert dsql.tables["project_customer_project"][0]["owner_user_id"] == "user-pm"
    assert _history(dsql) == []
    assert _outbox(dsql) == []
    assert publisher.published == []


@pytest.mark.parametrize(
    "member_active,member_pm,group_customers,message",
    [
        (False, True, (CUSTOMER,), "User 'user-pm2' is not active"),
        (
            True,
            False,
            (CUSTOMER,),
            "User 'user-pm2' does not hold the project-manager role",
        ),
        (
            True,
            True,
            ("c-2",),
            f"User 'user-pm2' does not cover customer '{CUSTOMER}'",
        ),
    ],
    ids=["inactive", "no-role", "no-coverage"],
)
def test_group_admin_assigning_ineligible_member_is_400_naming_condition(
    dsql: Any,
    vp: Any,
    publisher: Any,
    member_active: bool,
    member_pm: bool,
    group_customers: tuple[str, ...],
    message: str,
) -> None:
    _seed_group(
        dsql,
        admins=("user-pm1",),
        members=("user-pm2",),
        customers=group_customers,
    )
    _seed_user(dsql, "user-pm1")
    _seed_user(dsql, "user-pm2", active=member_active, pm=member_pm)
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner_group=GROUP_ID)],
    )
    with use_caller(PM1), pytest.raises(TmfApiError) as exc_info:
        assign_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/assign",
                body={"targetOwner": "user-pm2"},
            )
        )
    exc = exc_info.value
    assert exc.kind.value == 400
    assert exc.reason == "InvalidTarget"
    assert exc.message == message
    row = dsql.tables["project_customer_project"][0]
    assert row["owner_group_id"] == GROUP_ID
    assert row["owner_user_id"] is None
    assert _history(dsql) == []
    assert _outbox(dsql) == []
    assert publisher.published == []


def test_group_admin_who_is_member_assigns_themselves_is_200(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    _seed_group(dsql, admins=("user-pm1",), members=("user-pm1",))
    _seed_user(dsql, "user-pm1", customers=(CUSTOMER,))
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner_group=GROUP_ID)],
    )
    with use_caller(PM1):
        resp = assign_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/assign",
                body={"targetOwner": "user-pm1"},
            )
        )
    assert resp.status == 200
    assert resp.body["ownerUserId"] == "user-pm1"
    assert resp.body.get("ownerGroupId") is None
    assert len(_history(dsql)) == 1


def test_removed_group_admin_is_403_on_the_next_request(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    _seed_group(dsql, admins=("user-pm1",), members=("user-pm2",))
    _seed_user(dsql, "user-pm1")
    _seed_user(dsql, "user-pm2", customers=(CUSTOMER,))
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner_group=GROUP_ID)],
    )
    dsql.tables["identity_user_group_admin"] = []
    with use_caller(PM1), pytest.raises(TmfApiError) as exc_info:
        assign_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/assign",
                body={"targetOwner": "user-pm2"},
            )
        )
    exc = exc_info.value
    assert exc.kind.value == 403
    assert exc.message == "Access denied by policy"
    assert dsql.tables["project_customer_project"][0]["owner_group_id"] == GROUP_ID
    assert _history(dsql) == []
    assert _outbox(dsql) == []
    assert publisher.published == []


def test_plain_pm_assigning_group_owned_project_is_403_generic(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    _seed_group(dsql, admins=("user-pm1",), members=("user-pm2", "user-pm3"))
    _seed_user(dsql, "user-pm4", customers=(CUSTOMER,))
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner_group=GROUP_ID)],
    )
    with use_caller(PM4), pytest.raises(TmfApiError) as exc_info:
        assign_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/assign",
                body={"targetOwner": "user-pm2"},
            )
        )
    exc = exc_info.value
    assert exc.kind.value == 403
    assert exc.message == "Access denied by policy"
    assert GROUP_NAME not in exc.message
    assert dsql.tables["project_customer_project"][0]["owner_group_id"] == GROUP_ID
    assert _history(dsql) == []
    assert _outbox(dsql) == []
    assert publisher.published == []


@pytest.mark.parametrize("command", ["assign", "transfer"])
def test_group_member_who_is_not_admin_assign_or_transfer_is_403_generic(
    dsql: Any, vp: Any, publisher: Any, command: str
) -> None:
    """m-5834 (ISS-1; only a group administrator assigns a queued project to a
    member): a plain member of the owning group — not a group administrator —
    cannot assign or transfer a project waiting in their group's queue to an
    eligible non-member PM. The claim permit is guarded by
    ``!(context has targetUserGroups)`` (a group-owned assign/transfer always
    supplies ``targetUserGroups`` present-even-empty) and the assignment permit
    fails ``administeredGroups``, so Cedar denies → 403 generic (the member
    administers no group, so no group is named); owner unchanged, no history
    row, no outbox row, no event."""
    _seed_group(dsql, admins=("user-pm1",), members=("user-pm2",))
    _seed_user(dsql, "user-pm1")
    _seed_user(dsql, "user-pm2")
    _seed_user(dsql, "user-pm4", email="pm-4@example.internal", customers=(CUSTOMER,))
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner_group=GROUP_ID)],
    )
    handler = (
        assign_customer_project if command == "assign" else transfer_customer_project
    )
    with use_caller(PM2), pytest.raises(TmfApiError) as exc_info:
        handler(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/{command}",
                body={"targetOwner": "user-pm4"},
            )
        )
    exc = exc_info.value
    assert exc.kind.value == 403
    assert exc.reason == "Forbidden"
    assert exc.message == "Access denied by policy"
    assert GROUP_NAME not in exc.message
    decision = vp.calls[0]
    assert len(vp.calls) == 1
    assert decision["action"]["actionId"] == "manageProjectAssignment"
    assert decision["resource"]["entityType"] == "GroupQueue"
    assert decision["context"]["targetGroup"] == {"string": GROUP_ID}
    assert decision["context"]["memberGroups"] == {"set": [{"string": GROUP_ID}]}
    assert decision["context"]["administeredGroups"] == {"set": []}
    assert decision["context"]["targetUserGroups"] == {"set": []}
    assert "targetOwner" not in decision["context"]
    row = dsql.tables["project_customer_project"][0]
    assert row["owner_group_id"] == GROUP_ID
    assert row["owner_user_id"] is None
    assert _history(dsql) == []
    assert _outbox(dsql) == []
    assert publisher.published == []


@pytest.mark.parametrize(
    "caller,administered,message",
    [
        (PGM, False, "Access denied by policy"),
        (
            PM1,
            True,
            f"Assigning a project to user group '{GROUP_NAME}' requires the admin role",
        ),
    ],
    ids=["pgm", "group-admin"],
)
def test_non_admin_naming_a_group_target_is_403(
    dsql: Any,
    vp: Any,
    caller: Caller,
    administered: bool,
    message: str,
) -> None:
    if administered:
        _seed_group(dsql, admins=("user-pm1",))
        _seed_user(dsql, "user-pm1")
    dsql.seed("project_customer_project", [_project_row(PROJECT_ID)])
    with use_caller(caller), pytest.raises(TmfApiError) as exc_info:
        assign_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/assign",
                body={"targetGroupId": GROUP_ID},
            )
        )
    exc = exc_info.value
    assert exc.kind.value == 403
    assert exc.message == message
    decision = vp.calls[0]
    assert decision["resource"]["entityType"] == "GroupTarget"
    assert "targetGroup" not in decision["context"]
    assert "administeredGroups" not in decision["context"]
    row = dsql.tables["project_customer_project"][0]
    assert row["owner_user_id"] is None
    assert row["owner_group_id"] is None
    assert _history(dsql) == []
    assert _outbox(dsql) == []


def test_non_owner_transfer_is_403_naming_failing_authority(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    _seed_user(dsql, "user-pm3", customers=(CUSTOMER,))
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner="user-pm")],
    )
    with use_caller(PM2), pytest.raises(TmfApiError) as exc_info:
        transfer_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/transfer",
                body={"targetOwner": "user-pm3"},
            )
        )
    exc = exc_info.value
    assert exc.kind.value == 403
    assert exc.message == (
        "user-pm2 may not transfer a project it does not own or oversee"
    )
    assert vp.calls[0]["resource"]["entityType"] == "ProjectRecord"
    assert dsql.tables["project_customer_project"][0]["owner_user_id"] == "user-pm"
    assert _history(dsql) == []
    assert _outbox(dsql) == []
    assert publisher.published == []


@pytest.mark.parametrize("operation", ["claim", "assign", "transfer"])
def test_closed_project_is_409_after_the_cedar_decision(
    dsql: Any, vp: Any, publisher: Any, operation: str
) -> None:
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner="user-pm", state="closed")],
    )
    body = {"targetOwner": "user-pm3"} if operation != "claim" else None
    handler = {
        "claim": claim_customer_project,
        "assign": assign_customer_project,
        "transfer": transfer_customer_project,
    }[operation]
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        handler(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/{operation}",
                body=body,
            )
        )
    exc = exc_info.value
    assert exc.kind.value == 409
    assert exc.reason == "ProjectClosed"
    assert exc.message == (f"Project '{PROJECT_ID}' is closed and cannot be modified")
    assert len(vp.calls) == 1
    assert vp.calls[0]["action"]["actionId"] == "manageProjectAssignment"
    assert dsql.tables["project_customer_project"][0]["owner_user_id"] == "user-pm"
    assert _history(dsql) == []
    assert _outbox(dsql) == []
    assert publisher.published == []


def test_group_assignment_without_coverage_then_member_claim_400_and_reassign(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    """Review focus 1: the platform admin assigns a project to a group whose
    members do not cover its customer (200 — a group target is not
    coverage-filtered); the member's claim is refused 400 naming the customer
    and the project still waits in the group queue; the admin can reassign."""
    _seed_group(dsql, customers=("c-2",), members=("user-pm2",))
    _seed_user(dsql, "user-pm2", email="pm-2@example.internal")
    _seed_user(dsql, "user-pm", customers=(CUSTOMER,))
    dsql.seed("project_customer_project", [_project_row(PROJECT_ID)])
    with use_caller(ADMIN):
        assigned = assign_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/assign",
                body={"targetGroupId": GROUP_ID},
            )
        )
    assert assigned.status == 200
    assert assigned.body["ownerGroupId"] == GROUP_ID
    with use_caller(PM2), pytest.raises(TmfApiError) as exc_info:
        claim_customer_project(
            _request("POST", f"{BASE_PATH}/customerProject/{PROJECT_ID}/claim")
        )
    assert exc_info.value.kind.value == 400
    assert exc_info.value.message == (
        f"User 'user-pm2' does not cover customer '{CUSTOMER}'"
    )
    row = dsql.tables["project_customer_project"][0]
    assert row["owner_group_id"] == GROUP_ID
    assert row["owner_user_id"] is None
    with use_caller(ADMIN):
        reassigned = assign_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/assign",
                body={"targetOwner": "user-pm"},
            )
        )
    assert reassigned.status == 200
    assert reassigned.body["ownerUserId"] == "user-pm"
    assert len(_history(dsql)) == 2
    assert len(_outbox(dsql)) == 2


def test_assign_eligibility_directory_failure_is_503(dsql: Any, vp: Any) -> None:
    _seed_pm_directory(dsql)
    dsql.seed("project_customer_project", [_project_row(PROJECT_ID)])
    dsql._fail_on = "SELECT status FROM identity_user WHERE user_id"
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        assign_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject/{PROJECT_ID}/assign",
                body={"targetOwner": "user-pm"},
            )
        )
    exc = exc_info.value
    assert exc.kind.value == 503
    assert exc.reason == "ServiceUnavailable"
    assert exc.message == (
        "The identity directory is unreachable; the assignment target cannot be validated"
    )
    assert dsql.tables["project_customer_project"][0]["owner_user_id"] is None
    assert _history(dsql) == []


# -- idempotency (handler-level) --------------------------------------------


def test_command_requires_an_idempotency_key(as_caller: Any, dsql: Any) -> None:
    _seed_group(dsql)
    dsql.seed("project_customer_project", [_project_row(PROJECT_ID)])
    as_caller(ADMIN)
    response = _handler_call(
        assign_customer_project_handler,
        "POST",
        f"{BASE_PATH}/customerProject/{PROJECT_ID}/assign",
        body={"targetGroupId": GROUP_ID},
        key=None,
    )
    assert response["statusCode"] == 400
    assert _response_body(response)["reason"] == "MissingIdempotencyKey"
    assert dsql.tables["project_customer_project"][0]["owner_group_id"] is None
    assert _history(dsql) == []


def test_refused_command_does_not_consume_its_key_and_retry_succeeds(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    """Review focus 2: a 403 refusal does not consume the ``Idempotency-Key``;
    after the cause is fixed (the member joins the group) the same key executes
    successfully with one history row and one event, and a replay returns the
    stored original body with no second write."""
    _seed_group(dsql, admins=("user-pm1",))
    _seed_user(dsql, "user-pm1")
    _seed_user(dsql, "user-pm3", email="pm-3@example.internal", customers=(CUSTOMER,))
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, owner_group=GROUP_ID)],
    )
    as_caller(PM1)
    path = f"{BASE_PATH}/customerProject/{PROJECT_ID}/assign"
    body = {"targetOwner": "user-pm3"}
    refused = _handler_call(
        assign_customer_project_handler, "POST", path, body=body, key="k-group-1"
    )
    assert refused["statusCode"] == 403
    refused_body = _response_body(refused)
    assert refused_body["reason"] == "Forbidden"
    assert refused_body["message"] == (
        f"User 'user-pm3' is not a member of user group '{GROUP_NAME}'"
    )
    row = dsql.tables["project_customer_project"][0]
    assert row["owner_group_id"] == GROUP_ID
    assert row["owner_user_id"] is None
    assert _history(dsql) == []
    assert _outbox(dsql) == []
    dsql.seed_user_group_member(GROUP_ID, "user-pm3")
    retried = _handler_call(
        assign_customer_project_handler, "POST", path, body=body, key="k-group-1"
    )
    assert retried["statusCode"] == 200
    assert _response_body(retried)["ownerUserId"] == "user-pm3"
    assert len(_history(dsql)) == 1
    assert len(_outbox(dsql)) == 1
    assert len(publisher.published) == 1
    replayed = _handler_call(
        assign_customer_project_handler, "POST", path, body=body, key="k-group-1"
    )
    assert replayed["statusCode"] == 200
    assert replayed["body"] == retried["body"]
    assert len(_history(dsql)) == 1
    assert len(_outbox(dsql)) == 1
    assert len(publisher.published) == 1


def test_idempotent_replay_returns_the_original_body_without_second_write(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    _seed_pm_directory(dsql)
    dsql.seed("project_customer_project", [_project_row(PROJECT_ID)])
    as_caller(ADMIN)
    path = f"{BASE_PATH}/customerProject/{PROJECT_ID}/assign"
    body = {"targetOwner": "user-pm"}
    first = _handler_call(
        assign_customer_project_handler, "POST", path, body=body, key="k-replay"
    )
    second = _handler_call(
        assign_customer_project_handler, "POST", path, body=body, key="k-replay"
    )
    assert first["statusCode"] == 200
    assert second["statusCode"] == 200
    assert second["body"] == first["body"]
    assert _response_body(first)["ownerUserId"] == "user-pm"
    assert len(_history(dsql)) == 1
    assert len(_outbox(dsql)) == 1
    assert len(publisher.published) == 1


# -- task transfer ----------------------------------------------------------


def test_task_transfer_to_a_user_group_is_400_not_a_person(dsql: Any) -> None:
    _seed_group(dsql)
    with use_caller(PM), pytest.raises(TmfApiError) as exc_info:
        workspace.transfer_project_task(
            _request(
                "POST",
                f"{BASE_PATH}/projectTask/{TASK_ID}/transfer",
                body={"targetOwner": GROUP_ID},
            )
        )
    exc = exc_info.value
    assert exc.kind.value == 400
    assert exc.reason == "InvalidTarget"
    assert exc.message == (
        f"User group '{GROUP_ID}' is not a person; "
        "a task can only be assigned to a person"
    )


# -- group-queue read -------------------------------------------------------


def _seed_group_queue(conn: Any) -> None:
    conn.seed(
        "project_customer_project",
        [
            _project_row(
                QUEUE_A,
                owner_group=GROUP_ID,
                created_at=datetime(2026, 12, 1, tzinfo=UTC),
            ),
            _project_row(
                QUEUE_B,
                owner_group=GROUP_ID,
                created_at=datetime(2026, 12, 2, tzinfo=UTC),
            ),
            _project_row(
                QUEUE_C,
                owner_group=GROUP2_ID,
                customer="c-2",
                created_at=datetime(2026, 12, 3, tzinfo=UTC),
            ),
            _project_row("proj-unassigned"),
            _project_row("proj-person", owner="user-pm"),
        ],
    )


def test_group_queue_member_reads_page_with_paging_headers_and_fields(
    dsql: Any, vp: Any
) -> None:
    _seed_group(dsql, members=("user-pm2",))
    _seed_group(dsql, GROUP2_ID, name=GROUP2_NAME, customers=("c-2",))
    _seed_group_queue(dsql)
    with use_caller(PM2):
        resp = list_group_queue(_request("GET", f"{BASE_PATH}/groupQueue"))
    assert resp.status == 200
    assert resp.headers["X-Total-Count"] == "2"
    assert resp.headers["X-Result-Count"] == "2"
    entries = resp.body
    assert [entry["id"] for entry in entries] == [QUEUE_A, QUEUE_B]
    entry = entries[0]
    assert entry["@type"] == "GroupQueueEntry"
    assert entry["href"] == f"{BASE_PATH}/customerProject/{QUEUE_A}"
    assert entry["name"] == "Acme"
    assert entry["customerExternalId"] == CUSTOMER
    assert entry["state"] == "active"
    assert entry["executionReadiness"] == "pending"
    assert entry["ownerGroupId"] == GROUP_ID
    assert entry["ownerGroupName"] == GROUP_NAME
    assert entry["ownerDisplayName"] == GROUP_NAME
    assert entry["createdDate"] == datetime(2026, 12, 1, tzinfo=UTC).isoformat()
    assert "source" not in entry and "ownerUserId" not in entry
    decision = vp.calls[0]
    assert decision["action"]["actionId"] == "readProjectData"
    assert decision["resource"]["entityType"] == "GroupQueue"
    assert "targetGroup" not in decision["context"]
    assert decision["context"]["memberGroups"] == {"set": [{"string": GROUP_ID}]}
    assert decision["context"]["administeredGroups"] == {"set": []}
    with use_caller(PM2):
        selected = list_group_queue(
            _request("GET", f"{BASE_PATH}/groupQueue", query="fields=name")
        )
    assert selected.status == 200
    projected = selected.body[0]
    assert projected["name"] == "Acme"
    assert "ownerGroupName" in projected  # required survives the selection
    assert "ownerDisplayName" not in projected
    with use_caller(PM2), pytest.raises(TmfApiError) as exc_info:
        list_group_queue(
            _request("GET", f"{BASE_PATH}/groupQueue", query="fields=bogus")
        )
    assert exc_info.value.kind.value == 400
    assert exc_info.value.reason == "InvalidInput"


def test_group_queue_named_group_filter_and_outsider_refusal(
    dsql: Any, vp: Any
) -> None:
    _seed_group(dsql, members=("user-pm2",))
    _seed_group(dsql, GROUP2_ID, name=GROUP2_NAME, customers=("c-2",))
    _seed_group_queue(dsql)
    with use_caller(PM2):
        resp = list_group_queue(
            _request("GET", f"{BASE_PATH}/groupQueue", query=f"groupId={GROUP_ID}")
        )
    assert resp.status == 200
    assert [entry["id"] for entry in resp.body] == [QUEUE_A, QUEUE_B]
    assert resp.headers["X-Total-Count"] == "2"
    decision = vp.calls[-1]
    assert decision["context"]["targetGroup"] == {"string": GROUP_ID}
    assert decision["context"]["memberGroups"] == {"set": [{"string": GROUP_ID}]}
    with use_caller(PM2), pytest.raises(TmfApiError) as exc_info:
        list_group_queue(
            _request("GET", f"{BASE_PATH}/groupQueue", query=f"groupId={GROUP2_ID}")
        )
    exc = exc_info.value
    assert exc.kind.value == 403
    assert exc.reason == "Forbidden"
    assert exc.message == "Caller is not a member or administrator of that user group"
    assert vp.calls[-1]["context"]["targetGroup"] == {"string": GROUP2_ID}
    with use_caller(PM2), pytest.raises(TmfApiError) as exc_info:
        list_group_queue(
            _request("GET", f"{BASE_PATH}/groupQueue", query="groupId=not-a-uuid")
        )
    assert exc_info.value.kind.value == 400
    assert exc_info.value.reason == "InvalidInput"
    assert exc_info.value.message == "groupId must be a UUID"


def test_group_admin_reads_an_administered_group_queue(dsql: Any, vp: Any) -> None:
    _seed_group(dsql, admins=("user-pm1",))
    _seed_group(dsql, GROUP2_ID, name=GROUP2_NAME, customers=("c-2",))
    _seed_group_queue(dsql)
    with use_caller(PM1):
        named = list_group_queue(
            _request("GET", f"{BASE_PATH}/groupQueue", query=f"groupId={GROUP_ID}")
        )
        collection = list_group_queue(_request("GET", f"{BASE_PATH}/groupQueue"))
    assert named.status == 200
    assert [entry["id"] for entry in named.body] == [QUEUE_A, QUEUE_B]
    assert collection.status == 200
    assert [entry["id"] for entry in collection.body] == [QUEUE_A, QUEUE_B]
    assert vp.calls[-1]["context"]["administeredGroups"] == {
        "set": [{"string": GROUP_ID}]
    }


@pytest.mark.parametrize(
    "caller", [PM4, RO, OPS], ids=["outsider-pm", "read-only", "ops"]
)
def test_group_queue_refuses_callers_without_group_authority(
    dsql: Any, vp: Any, caller: Caller
) -> None:
    _seed_group(dsql)
    _seed_group_queue(dsql)
    with use_caller(caller), pytest.raises(TmfApiError) as exc_info:
        list_group_queue(_request("GET", f"{BASE_PATH}/groupQueue"))
    exc = exc_info.value
    assert exc.kind.value == 403
    assert exc.reason == "Forbidden"
    assert exc.message == "Caller is not a member or administrator of any user group"


def test_group_queue_admin_sees_every_group_and_unknown_named_group_is_empty(
    dsql: Any, vp: Any
) -> None:
    _seed_group(dsql)
    _seed_group(dsql, GROUP2_ID, name=GROUP2_NAME, customers=("c-2",))
    _seed_group_queue(dsql)
    with use_caller(ADMIN):
        all_page = list_group_queue(_request("GET", f"{BASE_PATH}/groupQueue"))
        unknown = list_group_queue(
            _request(
                "GET",
                f"{BASE_PATH}/groupQueue",
                query=f"groupId={UNKNOWN_GROUP_ID}",
            )
        )
    assert all_page.status == 200
    assert [entry["id"] for entry in all_page.body] == [QUEUE_A, QUEUE_B, QUEUE_C]
    assert all_page.headers["X-Total-Count"] == "3"
    assert [entry["ownerGroupName"] for entry in all_page.body] == [
        GROUP_NAME,
        GROUP_NAME,
        GROUP2_NAME,
    ]
    assert unknown.status == 200
    assert unknown.body == []
    assert unknown.headers["X-Total-Count"] == "0"


def test_group_queue_directory_failure_is_503(dsql: Any) -> None:
    dsql.seed(
        "project_customer_project",
        [_project_row(QUEUE_A, owner_group=GROUP_ID)],
    )
    dsql._fail_on = "SELECT group_id, 'member' FROM identity_user_group_member"
    with use_caller(PM2), pytest.raises(TmfApiError) as exc_info:
        list_group_queue(_request("GET", f"{BASE_PATH}/groupQueue"))
    exc = exc_info.value
    assert exc.kind.value in {503}
    assert exc.reason == "ServiceUnavailable"
    assert exc.message == "The identity directory is unreachable"


# -- eligible-target read ---------------------------------------------------


@pytest.mark.parametrize(
    "query,message",
    [
        ("", "Exactly one of customerProjectId or projectTaskId is required"),
        (
            f"customerProjectId={AT_PROJECT_ID}&projectTaskId={AT_TASK_ID}",
            "Exactly one of customerProjectId or projectTaskId is required",
        ),
        (
            f"projectTaskId={AT_TASK_ID}&kind=group",
            "kind=group is only offered for a customer project",
        ),
        (
            f"customerProjectId={AT_PROJECT_ID}&search=",
            "search must be between 1 and 100 characters",
        ),
        (
            f"customerProjectId={AT_PROJECT_ID}&search=%20%20",
            "search must be between 1 and 100 characters",
        ),
        (
            f"customerProjectId={AT_PROJECT_ID}&search={'x' * 101}",
            "search must be between 1 and 100 characters",
        ),
    ],
    ids=[
        "neither-scope",
        "both-scopes",
        "group-on-task",
        "empty-search",
        "blank-search",
        "long-search",
    ],
)
def test_assignment_target_boundary_validation(
    dsql: Any, vp: Any, query: str, message: str
) -> None:
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        list_assignment_target(
            _request("GET", f"{BASE_PATH}/assignmentTarget", query=query)
        )
    exc = exc_info.value
    assert exc.kind.value == 400
    assert exc.reason == "InvalidInput"
    assert exc.message == message
    assert vp.calls == []


def test_assignment_target_kind_and_fields_validation(dsql: Any, vp: Any) -> None:
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        list_assignment_target(
            _request(
                "GET",
                f"{BASE_PATH}/assignmentTarget",
                query=f"customerProjectId={AT_PROJECT_ID}&kind=team",
            )
        )
    assert exc_info.value.kind.value == 400
    assert exc_info.value.reason == "InvalidInput"
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        list_assignment_target(
            _request(
                "GET",
                f"{BASE_PATH}/assignmentTarget",
                query=f"customerProjectId={AT_PROJECT_ID}&fields=secretField",
            )
        )
    assert exc_info.value.kind.value == 400
    assert exc_info.value.reason == "InvalidInput"


def test_assignment_target_person_list_for_admin_offers_only_eligible_people(
    dsql: Any, vp: Any
) -> None:
    _seed_target_users(dsql)
    _seed_group(dsql, members=("e-pm2",))
    dsql.seed("project_customer_project", [_project_row(AT_PROJECT_ID)])
    with use_caller(ADMIN):
        resp = list_assignment_target(
            _request(
                "GET",
                f"{BASE_PATH}/assignmentTarget",
                query=f"customerProjectId={AT_PROJECT_ID}",
            )
        )
    assert resp.status == 200
    assert resp.headers["X-Total-Count"] == "2"
    assert resp.headers["X-Result-Count"] == "2"
    entries = resp.body
    assert [entry["id"] for entry in entries] == ["e-pm1", "e-pm2"]
    assert entries[0] == {
        "id": "e-pm1",
        "kind": "person",
        "displayName": "pm-1@example.internal",
    }
    assert entries[1] == {
        "id": "e-pm2",
        "kind": "person",
        "displayName": "pm-2@example.internal",
        "userGroups": [{"id": GROUP_ID, "name": GROUP_NAME}],
    }
    assert not {entry["id"] for entry in entries} & {
        "e-nocover",
        "e-ops",
        "e-inactive",
    }
    decision = vp.calls[0]
    assert decision["action"]["actionId"] == "manageProjectAssignment"
    assert decision["resource"]["entityType"] == "UnassignedQueue"
    with use_caller(ADMIN):
        selected = list_assignment_target(
            _request(
                "GET",
                f"{BASE_PATH}/assignmentTarget",
                query=f"customerProjectId={AT_PROJECT_ID}&fields=displayName",
            )
        )
    assert selected.status == 200
    assert selected.body[0] == {
        "id": "e-pm1",
        "kind": "person",
        "displayName": "pm-1@example.internal",
    }
    assert "userGroups" not in selected.body[1]


@pytest.mark.parametrize(
    "term,expected_ids",
    [
        ("Connectivity", ["e-pm2"]),
        ("pm-1@", ["e-pm1"]),
        ("e-pm1", []),
        ("no-match-term", []),
    ],
    ids=["group-name", "email-fragment", "identifier-not-matched", "no-match"],
)
def test_assignment_target_search_matches_display_and_group_names(
    dsql: Any, vp: Any, term: str, expected_ids: list[str]
) -> None:
    _seed_target_users(dsql)
    _seed_group(dsql, members=("e-pm2",))
    dsql.seed("project_customer_project", [_project_row(AT_PROJECT_ID)])
    with use_caller(ADMIN):
        resp = list_assignment_target(
            _request(
                "GET",
                f"{BASE_PATH}/assignmentTarget",
                query=f"customerProjectId={AT_PROJECT_ID}&search={quote(term)}",
            )
        )
    assert resp.status == 200
    assert [entry["id"] for entry in resp.body] == expected_ids


def test_assignment_target_search_escapes_like_metacharacters(
    dsql: Any, vp: Any
) -> None:
    _seed_target_users(dsql)
    _seed_user(dsql, "e-percent", display_name="100% Coverage", customers=(CUSTOMER,))
    _seed_user(
        dsql, "e-other-percent", display_name="100X Coverage", customers=(CUSTOMER,)
    )
    _seed_user(dsql, "e-under", display_name="a_b label", customers=(CUSTOMER,))
    _seed_user(dsql, "e-other-under", display_name="axb label", customers=(CUSTOMER,))
    _seed_user(dsql, "e-slash", display_name="c\\d label", customers=(CUSTOMER,))
    _seed_user(dsql, "e-other-slash", display_name="cd label", customers=(CUSTOMER,))
    dsql.seed("project_customer_project", [_project_row(AT_PROJECT_ID)])

    def ids_for(term: str) -> list[str]:
        with use_caller(ADMIN):
            resp = list_assignment_target(
                _request(
                    "GET",
                    f"{BASE_PATH}/assignmentTarget",
                    query=(f"customerProjectId={AT_PROJECT_ID}&search={quote(term)}"),
                )
            )
        assert resp.status == 200
        return [entry["id"] for entry in resp.body]

    assert ids_for("100%") == ["e-percent"]
    assert ids_for("a_b") == ["e-under"]
    assert ids_for("c\\d") == ["e-slash"]


def test_assignment_target_owner_pm_reads_and_other_pm_is_403(
    dsql: Any, vp: Any
) -> None:
    _seed_target_users(dsql)
    _seed_group(dsql, members=("e-pm2",))
    _seed_user(dsql, "e-other", email="other@example.internal", customers=(CUSTOMER,))
    dsql.seed(
        "project_customer_project",
        [_project_row(AT_OWNED_ID, owner="e-pm1")],
    )
    with use_caller(CALLER_EPM1):
        resp = list_assignment_target(
            _request(
                "GET",
                f"{BASE_PATH}/assignmentTarget",
                query=f"customerProjectId={AT_OWNED_ID}",
            )
        )
    assert resp.status == 200
    assert "e-pm2" in {entry["id"] for entry in resp.body}
    decision = vp.calls[0]
    assert decision["resource"]["entityType"] == "ProjectRecord"
    assert decision["context"]["targetOwner"] == {"string": "e-pm1"}
    assert "targetGroup" not in decision["context"]
    with use_caller(CALLER_EOTHER), pytest.raises(TmfApiError) as exc_info:
        list_assignment_target(
            _request(
                "GET",
                f"{BASE_PATH}/assignmentTarget",
                query=f"customerProjectId={AT_OWNED_ID}",
            )
        )
    exc = exc_info.value
    assert exc.kind.value == 403
    assert exc.message == (f"Caller may not assign or transfer project '{AT_OWNED_ID}'")
    assert len(vp.calls) == 2


def test_assignment_target_group_owned_project_group_admin_only_and_member_filtered(
    dsql: Any, vp: Any
) -> None:
    _seed_target_users(dsql)
    _seed_user(dsql, "e-gadmin", email="gadmin@example.internal")
    _seed_user(dsql, "e-gadmin2", email="gadmin2@example.internal")
    _seed_group(dsql, admins=("e-gadmin", "e-gadmin2"), members=("e-pm2",))
    _seed_group(
        dsql, GROUP2_ID, name=GROUP2_NAME, customers=("c-2",), admins=("e-gadmin2",)
    )
    dsql.seed(
        "project_customer_project",
        [_project_row(AT_GROUP_OWNED_ID, owner_group=GROUP_ID)],
    )
    with use_caller(CALLER_EGROUP_ADMIN):
        admin_resp = list_assignment_target(
            _request(
                "GET",
                f"{BASE_PATH}/assignmentTarget",
                query=f"customerProjectId={AT_GROUP_OWNED_ID}",
            )
        )
    assert admin_resp.status == 200
    assert [entry["id"] for entry in admin_resp.body] == ["e-pm2"]
    assert admin_resp.body[0]["userGroups"] == [{"id": GROUP_ID, "name": GROUP_NAME}]
    decision = vp.calls[0]
    assert decision["action"]["actionId"] == "readAssignmentTarget"
    assert decision["resource"]["entityType"] == "AssignmentTarget"
    assert decision["context"]["targetGroup"] == {"string": GROUP_ID}
    assert decision["context"]["administeredGroups"] == {"set": [{"string": GROUP_ID}]}
    with use_caller(CALLER_EPM2), pytest.raises(TmfApiError) as exc_info:
        list_assignment_target(
            _request(
                "GET",
                f"{BASE_PATH}/assignmentTarget",
                query=f"customerProjectId={AT_GROUP_OWNED_ID}",
            )
        )
    assert exc_info.value.kind.value == 403
    assert exc_info.value.message == (
        f"Caller may not assign or transfer project '{AT_GROUP_OWNED_ID}'"
    )
    with (
        use_caller(
            Caller(kind="user", subject="e-gadmin3", roles=("customerProjectManager",))
        ),
        pytest.raises(TmfApiError) as exc_info,
    ):
        list_assignment_target(
            _request(
                "GET",
                f"{BASE_PATH}/assignmentTarget",
                query=f"customerProjectId={AT_GROUP_OWNED_ID}",
            )
        )
    assert exc_info.value.kind.value == 403
    with use_caller(ADMIN):
        platform = list_assignment_target(
            _request(
                "GET",
                f"{BASE_PATH}/assignmentTarget",
                query=f"customerProjectId={AT_GROUP_OWNED_ID}",
            )
        )
    assert platform.status == 200
    assert {"e-pm1", "e-pm2"} <= {entry["id"] for entry in platform.body}


def test_assignment_target_group_list_is_admin_only(dsql: Any, vp: Any) -> None:
    _seed_target_users(dsql)
    _seed_user(dsql, "e-gadmin")
    _seed_group(dsql, admins=("e-gadmin",), members=("e-pm2",))
    _seed_group(dsql, GROUP2_ID, name=GROUP2_NAME, customers=("c-2",))
    dsql.seed("project_customer_project", [_project_row(AT_PROJECT_ID)])
    with use_caller(ADMIN):
        resp = list_assignment_target(
            _request(
                "GET",
                f"{BASE_PATH}/assignmentTarget",
                query=f"customerProjectId={AT_PROJECT_ID}&kind=group",
            )
        )
    assert resp.status == 200
    assert resp.body == [
        {"id": GROUP_ID, "kind": "group", "displayName": GROUP_NAME},
        {"id": GROUP2_ID, "kind": "group", "displayName": GROUP2_NAME},
    ]
    decision = vp.calls[0]
    assert decision["resource"]["entityType"] == "GroupTarget"
    assert decision["action"]["actionId"] == "manageProjectAssignment"
    assert "targetGroup" not in decision["context"]
    for caller in (PGM, CALLER_EGROUP_ADMIN):
        with use_caller(caller), pytest.raises(TmfApiError) as exc_info:
            list_assignment_target(
                _request(
                    "GET",
                    f"{BASE_PATH}/assignmentTarget",
                    query=f"customerProjectId={AT_PROJECT_ID}&kind=group",
                )
            )
        assert exc_info.value.kind.value == 403
        assert exc_info.value.message == (
            f"Caller may not assign or transfer project '{AT_PROJECT_ID}'"
        )


def test_assignment_target_task_list_excludes_the_current_owner(
    dsql: Any, vp: Any
) -> None:
    _seed_target_users(dsql)
    _seed_user(dsql, "e-gadmin")
    _seed_group(dsql, admins=("e-gadmin",), members=("e-pm2",))
    dsql.seed("project_customer_project", [_project_row(AT_OWNED_ID, owner="e-pm1")])
    dsql.seed("project_task", [_task_row(AT_TASK_ID, AT_OWNED_ID, owner="e-pm1")])
    with use_caller(CALLER_EPM1):
        resp = list_assignment_target(
            _request(
                "GET",
                f"{BASE_PATH}/assignmentTarget",
                query=f"projectTaskId={AT_TASK_ID}",
            )
        )
    assert resp.status == 200
    ids = {entry["id"] for entry in resp.body}
    # Any active user other than the task's current owner (no role/coverage
    # condition); the deactivated user and the current owner are excluded.
    assert ids == {"e-gadmin", "e-pm2", "e-nocover", "e-ops"}
    decision = vp.calls[0]
    assert decision["resource"]["entityType"] == "ProjectRecord"
    assert decision["context"]["targetOwner"] == {"string": "e-pm1"}
    with use_caller(CALLER_EGROUP_ADMIN), pytest.raises(TmfApiError) as exc_info:
        list_assignment_target(
            _request(
                "GET",
                f"{BASE_PATH}/assignmentTarget",
                query=f"projectTaskId={AT_TASK_ID}",
            )
        )
    assert exc_info.value.kind.value == 403
    assert exc_info.value.message == (
        f"Caller may not assign or transfer task '{AT_TASK_ID}'"
    )


def test_assignment_target_task_on_group_owned_project_refuses_group_admin(
    dsql: Any, vp: Any
) -> None:
    _seed_target_users(dsql)
    _seed_user(dsql, "e-gadmin")
    _seed_group(dsql, admins=("e-gadmin",), members=("e-pm2",))
    dsql.seed(
        "project_customer_project",
        [_project_row(AT_GROUP_OWNED_ID, owner_group=GROUP_ID)],
    )
    dsql.seed(
        "project_task",
        [_task_row(AT_TASK_GROUP_ID, AT_GROUP_OWNED_ID, owner=None)],
    )
    with use_caller(CALLER_EGROUP_ADMIN), pytest.raises(TmfApiError) as exc_info:
        list_assignment_target(
            _request(
                "GET",
                f"{BASE_PATH}/assignmentTarget",
                query=f"projectTaskId={AT_TASK_GROUP_ID}",
            )
        )
    exc = exc_info.value
    assert exc.kind.value == 403
    assert exc.message == (
        f"Caller may not assign or transfer task '{AT_TASK_GROUP_ID}'"
    )
    decision = vp.calls[0]
    assert decision["resource"]["entityType"] == "ProjectRecord"
    assert "targetOwner" not in decision["context"]
    with use_caller(ADMIN):
        resp = list_assignment_target(
            _request(
                "GET",
                f"{BASE_PATH}/assignmentTarget",
                query=f"projectTaskId={AT_TASK_GROUP_ID}",
            )
        )
    assert resp.status == 200
    assert "e-pm2" in {entry["id"] for entry in resp.body}


@pytest.mark.parametrize(
    "query,resource_name",
    [
        (f"customerProjectId={UNKNOWN_PROJECT_ID}", "customer project"),
        (f"projectTaskId={UNKNOWN_TASK_ID}", "project task"),
        ("customerProjectId=not-a-uuid", "customer project"),
    ],
    ids=["unknown-project", "unknown-task", "non-uuid-project"],
)
def test_assignment_target_unknown_scope_is_404(
    dsql: Any, vp: Any, query: str, resource_name: str
) -> None:
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        list_assignment_target(
            _request("GET", f"{BASE_PATH}/assignmentTarget", query=query)
        )
    exc = exc_info.value
    assert exc.kind.value == 404
    assert exc.reason == "NotFound"
    assert resource_name in exc.message
    assert vp.calls == []


def test_assignment_target_directory_failure_is_503(dsql: Any, vp: Any) -> None:
    _seed_target_users(dsql)
    _seed_group(dsql, members=("e-pm2",))
    dsql.seed("project_customer_project", [_project_row(AT_PROJECT_ID)])
    dsql._fail_on = "SELECT count(*) FROM identity_user u WHERE"
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        list_assignment_target(
            _request(
                "GET",
                f"{BASE_PATH}/assignmentTarget",
                query=f"customerProjectId={AT_PROJECT_ID}",
            )
        )
    exc = exc_info.value
    assert exc.kind.value == 503
    assert exc.reason == "ServiceUnavailable"
    assert exc.message == "The identity directory is unreachable"


# -- rule CRUD with group targets -------------------------------------------


def test_admin_creates_group_target_rule_and_pgm_is_403(dsql: Any, vp: Any) -> None:
    _seed_pm_directory(dsql)
    body = {
        "priority": 30,
        "customerExternalId": CUSTOMER,
        "targetGroupId": GROUP_ID,
    }
    with use_caller(ADMIN):
        created = create_project_assignment_rule(
            _request("POST", f"{BASE_PATH}/projectAssignmentRule", body=body)
        )
    assert created.status == 201
    assert created.body["targetGroupId"] == GROUP_ID
    assert created.body["targetUserId"] is None
    assert any(
        entry.get("action") == "rule.create"
        for entry in dsql.tables.get("identity_audit_entry", [])
    )
    with use_caller(PGM), pytest.raises(TmfApiError) as exc_info:
        create_project_assignment_rule(
            _request("POST", f"{BASE_PATH}/projectAssignmentRule", body=body)
        )
    assert exc_info.value.kind.value == 403
    assert len(dsql.tables["project_assignment_rule"]) == 1
    decision = vp.calls[-1]
    assert decision["resource"]["entityType"] == "ProjectAssignmentRule"
    assert decision["context"]["targetGroup"] == {"string": GROUP_ID}
    assert "targetUserId" not in decision["context"]


@pytest.mark.parametrize(
    "body,message",
    [
        (
            {"priority": 1, "customerExternalId": CUSTOMER},
            "Exactly one of targetUserId or targetGroupId is required",
        ),
        (
            {
                "priority": 1,
                "customerExternalId": CUSTOMER,
                "targetUserId": "user-pm",
                "targetGroupId": GROUP_ID,
            },
            "Exactly one of targetUserId or targetGroupId is required",
        ),
        (
            {
                "priority": 1,
                "customerExternalId": CUSTOMER,
                "targetGroupId": "not-a-uuid",
            },
            "targetGroupId must be a UUID",
        ),
    ],
    ids=["neither", "both", "non-uuid-group"],
)
def test_rule_create_target_pair_validation(
    dsql: Any, vp: Any, body: dict[str, Any], message: str
) -> None:
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        create_project_assignment_rule(
            _request("POST", f"{BASE_PATH}/projectAssignmentRule", body=body)
        )
    exc = exc_info.value
    assert exc.kind.value == 400
    assert exc.reason == "InvalidInput"
    assert exc.message == message
    assert vp.calls == []
    assert dsql.tables.get("project_assignment_rule", []) == []


def test_admin_patch_retargets_rule_from_person_to_group(dsql: Any, vp: Any) -> None:
    dsql.seed("project_assignment_rule", [_rule_row()])
    with use_caller(ADMIN):
        patched = patch_project_assignment_rule(
            _request(
                "PATCH",
                f"{BASE_PATH}/projectAssignmentRule/{RULE_ID}",
                body={"targetUserId": None, "targetGroupId": GROUP_ID},
            )
        )
    assert patched.status == 200
    assert patched.body["targetGroupId"] == GROUP_ID
    assert patched.body["targetUserId"] is None
    row = dsql.tables["project_assignment_rule"][0]
    assert row["target_user_id"] is None
    assert row["target_group_id"] == GROUP_ID
    assert any(
        entry.get("action") == "rule.update"
        for entry in dsql.tables.get("identity_audit_entry", [])
    )


def test_rule_patch_invalid_merged_target_pair_is_400(dsql: Any, vp: Any) -> None:
    dsql.seed("project_assignment_rule", [_rule_row()])
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        patch_project_assignment_rule(
            _request(
                "PATCH",
                f"{BASE_PATH}/projectAssignmentRule/{RULE_ID}",
                body={"targetGroupId": GROUP_ID},
            )
        )
    exc = exc_info.value
    assert exc.kind.value == 400
    assert exc.reason == "InvalidInput"
    assert exc.message == ("Exactly one of targetUserId or targetGroupId is required")
    row = dsql.tables["project_assignment_rule"][0]
    assert row["target_user_id"] == "user-pm"
    assert row.get("target_group_id") is None
    assert not any(
        entry.get("action") == "rule.update"
        for entry in dsql.tables.get("identity_audit_entry", [])
    )


def test_pgm_cannot_patch_a_rule_to_a_group_target(dsql: Any, vp: Any) -> None:
    _seed_pgm_directory(dsql)
    dsql.seed("project_assignment_rule", [_rule_row()])
    with use_caller(PGM), pytest.raises(TmfApiError) as exc_info:
        patch_project_assignment_rule(
            _request(
                "PATCH",
                f"{BASE_PATH}/projectAssignmentRule/{RULE_ID}",
                body={"targetUserId": None, "targetGroupId": GROUP_ID},
            )
        )
    assert exc_info.value.kind.value == 403
    row = dsql.tables["project_assignment_rule"][0]
    assert row["target_user_id"] == "user-pm"
    assert row.get("target_group_id") is None
    assert not any(
        entry.get("action") == "rule.update"
        for entry in dsql.tables.get("identity_audit_entry", [])
    )


# --------------------------------------------------------------------------
# D-1 — a rule row loaded from PostgreSQL carries target_group_id as
# uuid.UUID: the rule resource, the rule-scope decision and the merged-pair
# validation must stringify it
# --------------------------------------------------------------------------


def test_rule_resource_stringifies_a_uuid_target_group_id(dsql: Any, vp: Any) -> None:
    group_id = uuid.uuid4()
    dsql.seed(
        "project_assignment_rule",
        [
            {
                **_rule_row(),
                "target_user_id": None,
                "target_group_id": group_id,
            }
        ],
    )
    with use_caller(ADMIN):
        resp = get_project_assignment_rule(
            _request("GET", f"{BASE_PATH}/projectAssignmentRule/{RULE_ID}")
        )
    assert resp.status == 200
    assert resp.body["targetGroupId"] == str(group_id)
    assert isinstance(resp.body["targetGroupId"], str)
    assert json.loads(json.dumps(resp.body))["targetGroupId"] == str(group_id)
    assert resp.body["targetUserId"] is None


def test_patch_group_target_rule_with_uuid_row_returns_strings(
    dsql: Any, vp: Any
) -> None:
    group_id = uuid.uuid4()
    dsql.seed(
        "project_assignment_rule",
        [
            {
                **_rule_row(),
                "target_user_id": None,
                "target_group_id": group_id,
            }
        ],
    )
    with use_caller(ADMIN):
        resp = patch_project_assignment_rule(
            _request(
                "PATCH",
                f"{BASE_PATH}/projectAssignmentRule/{RULE_ID}",
                body={"priority": 20},
            )
        )
    assert resp.status == 200
    assert resp.body["priority"] == 20
    assert resp.body["targetGroupId"] == str(group_id)
    assert isinstance(resp.body["targetGroupId"], str)
    assert resp.body["targetUserId"] is None
    assert json.loads(json.dumps(resp.body))["targetGroupId"] == str(group_id)
    row = dsql.tables["project_assignment_rule"][0]
    assert row["target_group_id"] == str(group_id)
    assert row["target_user_id"] is None
    assert any(
        entry.get("action") == "rule.update"
        for entry in dsql.tables.get("identity_audit_entry", [])
    )
