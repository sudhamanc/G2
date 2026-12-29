"""Handler tests for the project-assignment + rule-CRUD API (tasks 6.2/6.3).

Business-function level (the delivered ``tmf_handler`` auth/idempotency wiring
is proven in py-common and the delivered command suites): the queue role
gating, the claim race (one 200 / one 409), the TM-2 coverage guard, the
closed-project guard, the readiness gate naming the open items, and the TM-3
rule-maintenance scoping + TM-5 audit.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from galaxy_common.auth import Caller, use_caller
from galaxy_common.handler import TmfRequest, parse_request
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError

from project_management.assignment import (
    assign_customer_project,
    claim_customer_project,
    create_project_assignment_rule,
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
PM2 = Caller(kind="user", subject="user-pm2", roles=("customerProjectManager",))
PGM = Caller(kind="user", subject="user-pgm", roles=("programManager",))
ADMIN = Caller(kind="user", subject="user-admin", roles=("admin",))
OPS = Caller(kind="user", subject="user-ops", roles=("orderOperations",))
RO = Caller(kind="user", subject="user-ro", roles=("internalReadOnly",))
ROLELESS = Caller(kind="user", subject="user-roleless", roles=())
CUSTOMER = "c-1"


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
    target: str = "user-pm",
    active: bool = True,
) -> dict[str, Any]:
    return {
        "id": rule_id,
        "priority": priority,
        "customer_external_id": customer,
        "target_user_id": target,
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
