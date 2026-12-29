"""Unit tests for the create/patch handlers (task 4.3) — the spec scenarios
"Duplicate command submission is idempotent", "Non-patchable field is
rejected", "Risk is raised and closed", "Task is assigned and completed",
"Rejected change publishes nothing" and the terminal-status 409."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import ADMIN, ASSIGNED_CUSTOMER, PM, UNASSIGNED_CUSTOMER
from galaxy_common import db
from galaxy_common.testing import make_api_event

from project_management import deps, repository, writes
from project_management.config import BASE_PATH

NOW = datetime(2026, 12, 14, 9, 0, 0, tzinfo=UTC)


def _post(
    handler: Any, path: str, body: Any, key: str | None = "k-1"
) -> dict[str, Any]:
    headers = {"Idempotency-Key": key} if key is not None else {}
    return handler(
        make_api_event(method="POST", path=path, headers=headers, body=body), None
    )


def _patch(
    handler: Any, path: str, body: Any, key: str | None = "k-1"
) -> dict[str, Any]:
    headers = {"Idempotency-Key": key} if key is not None else {}
    return handler(
        make_api_event(method="PATCH", path=path, headers=headers, body=body), None
    )


@pytest.fixture
def project_id(dsql: Any) -> str:
    """A project of the assigned customer (c-1)."""

    def work(conn: Any) -> str:
        row = repository.insert_manual_project(
            conn,
            project_id=str(uuid.uuid4()),
            customer_external_id=ASSIGNED_CUSTOMER,
            name="Acme rollout",
            description=None,
        )
        return str(row["id"])

    return db.transaction(work, provider=deps.get_provider())


def _seed_checklist(dsql: Any, checklist_id: str, project_id: str, kind: str) -> None:
    dsql.seed(
        "project_checklist",
        [
            {
                "id": checklist_id,
                "customer_project_id": project_id,
                "kind": kind,
                "template_id": None,
                "created_at": NOW,
            }
        ],
    )


def _seed_checklist_item(
    dsql: Any,
    item_id: str,
    checklist_id: str,
    label: str,
    *,
    mandatory: bool = True,
    state: str = "open",
    item_key: str | None = None,
) -> None:
    dsql.seed(
        "project_checklist_item",
        [
            {
                "id": item_id,
                "project_checklist_id": checklist_id,
                "template_item_id": None,
                "item_key": item_key,
                "label": label,
                "mandatory": mandatory,
                "state": state,
                "assigned_to_user_id": None,
                "completed_by_user_id": "user-pm" if state == "complete" else None,
                "completed_at": NOW if state == "complete" else None,
                "created_at": NOW,
            }
        ],
    )


def _seed_acceptance(dsql: Any, project_id: str) -> None:
    dsql.seed(
        "project_customer_acceptance",
        [
            {
                "id": "acc-1",
                "customer_project_id": project_id,
                "accepted_by_user_id": "user-pm",
                "accepted_at": NOW,
                "evidence_reference": "ev-1",
            }
        ],
    )


def _close_project(project_id: str) -> None:
    def work(conn: Any) -> None:
        conn.execute(
            "UPDATE project_customer_project SET state = 'closed' WHERE id = %s",
            (project_id,),
        )

    db.transaction(work, provider=deps.get_provider())


def _seed_rule_match(dsql: Any, *, target: str = PM.subject) -> None:
    """An active rule mapping the assigned customer to ``target`` plus the
    directory rows that validate the target (active project manager covering
    ``ASSIGNED_CUSTOMER``; the customer assignment is seeded by the ``dsql``
    fixture)."""
    dsql.seed("identity_user", [{"user_id": target, "status": "active"}])
    dsql.seed("identity_role", [{"id": "role-pm", "name": "customerProjectManager"}])
    dsql.seed("identity_user_role", [{"user_id": target, "role_id": "role-pm"}])
    dsql.seed(
        "project_assignment_rule",
        [
            {
                "id": "rule-1",
                "priority": 1,
                "customer_external_id": ASSIGNED_CUSTOMER,
                "target_user_id": target,
                "active": True,
                "created_at": NOW,
                "updated_at": NOW,
            }
        ],
    )


# --------------------------------------------------------------------------
# customerProject create/patch
# --------------------------------------------------------------------------


def test_duplicate_command_submission_is_idempotent(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    body = {"customerExternalId": ASSIGNED_CUSTOMER, "name": "New project"}
    first = _post(
        writes.create_customer_project_handler, f"{BASE_PATH}/customerProject", body
    )
    assert first["statusCode"] == 201
    assert "location" in {k.lower() for k in first["headers"]}

    second = _post(
        writes.create_customer_project_handler, f"{BASE_PATH}/customerProject", body
    )
    assert second["statusCode"] == 201
    assert second["body"] == first["body"]

    # Exactly one project exists.
    def count(conn: Any) -> int:
        return len(conn.tables["project_customer_project"])

    assert db.transaction(count, provider=deps.get_provider()) == 1
    # Exactly one create event published.
    assert len(publisher.published) == 1
    assert (
        publisher.published[0]["type"]
        == "galaxy.project-management.CustomerProjectCreateEvent"
    )


def test_create_without_idempotency_key_is_rejected(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    response = _post(
        writes.create_customer_project_handler,
        f"{BASE_PATH}/customerProject",
        {"customerExternalId": ASSIGNED_CUSTOMER, "name": "x"},
        key=None,
    )
    assert response["statusCode"] == 400
    body = json.loads(response["body"])
    assert body["reason"] == "MissingIdempotencyKey"
    assert publisher.published == []


def test_create_with_unknown_field_is_rejected(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """T3: the closed create payload rejects an unknown key."""
    as_caller(ADMIN)
    response = _post(
        writes.create_customer_project_handler,
        f"{BASE_PATH}/customerProject",
        {"customerExternalId": ASSIGNED_CUSTOMER, "name": "x", "source": "orderFeed"},
    )
    assert response["statusCode"] == 400
    assert publisher.published == []


def test_create_for_unassigned_customer_is_refused_no_row(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """T1/T2: the per-item manageProjectData decision on the payload's
    customer — deny → 403, nothing written, no event."""
    as_caller(PM)
    response = _post(
        writes.create_customer_project_handler,
        f"{BASE_PATH}/customerProject",
        {"customerExternalId": UNASSIGNED_CUSTOMER, "name": "Sneaky"},
    )
    assert response["statusCode"] == 403

    def count(conn: Any) -> int:
        return len(conn.tables.get("project_customer_project", []))

    assert db.transaction(count, provider=deps.get_provider()) == 0
    assert publisher.published == []


def test_rule_match_at_creation_returns_the_rule_assigned_owner(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """DEF-PM-05 / Spec: 'Matching rule assigns the owner at creation' — the
    rule evaluation runs after the creation transaction commits (D3), so the
    201 resource must be built from the refreshed committed row and carry the
    rule-assigned ``ownerUserId``."""
    _seed_rule_match(dsql)
    as_caller(ADMIN)
    created = _post(
        writes.create_customer_project_handler,
        f"{BASE_PATH}/customerProject",
        {"customerExternalId": ASSIGNED_CUSTOMER, "name": "Rule assigned"},
    )
    assert created["statusCode"] == 201, created["body"]
    body = json.loads(created["body"])
    assert body["ownerUserId"] == PM.subject
    row = db.transaction(
        lambda conn: repository.get_project_by_id(conn, body["id"]),
        provider=deps.get_provider(),
    )
    assert row is not None
    assert row["owner_user_id"] == PM.subject


def test_rule_match_creation_succeeds_when_the_response_refresh_fails(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail-safe (D3): a failure refreshing the post-rule row never fails an
    already-committed creation — the 201 falls back to the creation row."""
    _seed_rule_match(dsql)
    as_caller(ADMIN)

    def _boom(conn: Any, project_id: str) -> Any:
        raise RuntimeError("refresh read failed")

    monkeypatch.setattr(repository, "get_project_by_id", _boom)
    created = _post(
        writes.create_customer_project_handler,
        f"{BASE_PATH}/customerProject",
        {"customerExternalId": ASSIGNED_CUSTOMER, "name": "Rule assigned"},
    )
    assert created["statusCode"] == 201, created["body"]
    projects = dsql.tables["project_customer_project"]
    assert len(projects) == 1
    assert projects[0]["owner_user_id"] == PM.subject


def test_non_patchable_field_is_rejected(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """T3: a PATCH carrying the project's id or customer reference is a 400
    naming the key; the project is unchanged."""
    as_caller(ADMIN)
    response = _patch(
        writes.patch_customer_project_handler,
        f"{BASE_PATH}/customerProject/{project_id}",
        {"customerExternalId": "c-evil"},
    )
    assert response["statusCode"] == 400
    body = json.loads(response["body"])
    assert body["code"] == "400"
    assert body["reason"] == "InvalidInput"
    assert "customerExternalId" in body["message"]

    row = db.transaction(
        lambda conn: repository.get_project_by_id(conn, project_id),
        provider=deps.get_provider(),
    )
    assert row is not None
    assert row["customer_external_id"] == ASSIGNED_CUSTOMER
    # A rejected change publishes nothing.
    assert publisher.published == []


def test_patch_renames_and_closes_with_events(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    as_caller(ADMIN)
    response = _patch(
        writes.patch_customer_project_handler,
        f"{BASE_PATH}/customerProject/{project_id}",
        {"name": "Renamed"},
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["name"] == "Renamed"
    # A rename publishes no state-change event (only state changes do).
    assert publisher.published == []

    # 4.10 closure gate: a complete closure checklist plus a captured
    # customer-acceptance record is required to close.
    _seed_checklist(dsql, "cl-closure", project_id, "closure")
    _seed_checklist_item(
        dsql,
        "ci-acc",
        "cl-closure",
        "Customer acceptance",
        state="complete",
        item_key="customerAcceptance",
    )
    _seed_acceptance(dsql, project_id)

    response = _patch(
        writes.patch_customer_project_handler,
        f"{BASE_PATH}/customerProject/{project_id}",
        {"state": "closed"},
        key="k-2",
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["state"] == "closed"
    assert len(publisher.published) == 1
    envelope = publisher.published[0]
    assert (
        envelope["type"] == "galaxy.project-management.CustomerProjectStateChangeEvent"
    )
    assert envelope["subject"] == project_id
    assert envelope["data"]["event"]["customerProject"]["state"] == "closed"


def test_patch_with_unknown_state_is_rejected(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    as_caller(ADMIN)
    response = _patch(
        writes.patch_customer_project_handler,
        f"{BASE_PATH}/customerProject/{project_id}",
        {"state": "bogus"},
    )
    assert response["statusCode"] == 400
    assert publisher.published == []


def test_patch_missing_project_is_404(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    missing = str(uuid.uuid4())
    response = _patch(
        writes.patch_customer_project_handler,
        f"{BASE_PATH}/customerProject/{missing}",
        {"name": "x"},
    )
    assert response["statusCode"] == 404
    assert publisher.published == []


# --------------------------------------------------------------------------
# 4.10 — closure gate (pinned order) and the closed-project guard
# --------------------------------------------------------------------------


def test_close_without_closure_checklist_is_409_no_closure_checklist(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """Scenario: Closing a project with no closure checklist is refused.

    The first gate step: no closure checklist → 409 ``NoClosureChecklist``
    even when no customer-acceptance record exists; the project stays active
    and no event is published."""
    as_caller(ADMIN)
    response = _patch(
        writes.patch_customer_project_handler,
        f"{BASE_PATH}/customerProject/{project_id}",
        {"state": "closed"},
    )
    assert response["statusCode"] == 409
    body = json.loads(response["body"])
    assert body["reason"] == "NoClosureChecklist"
    assert "closure checklist" in body["message"]
    assert "openItems" not in body
    row = db.transaction(
        lambda conn: repository.get_project_by_id(conn, project_id),
        provider=deps.get_provider(),
    )
    assert row is not None and row["state"] == "active"
    assert publisher.published == []


def test_close_with_open_mandatory_closure_items_is_409_naming_each_item(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """Scenario: Closure is refused while mandatory items are open.

    Open mandatory closure items are reported before the missing acceptance
    record; each open mandatory item is named (id, label, mandatory) and an
    open optional item never blocks; the project stays active, no event."""
    as_caller(ADMIN)
    _seed_checklist(dsql, "cl-closure", project_id, "closure")
    _seed_checklist_item(dsql, "cc-1", "cl-closure", "Supplier invoice clearance")
    _seed_checklist_item(dsql, "cc-2", "cl-closure", "Final site sign-off")
    _seed_checklist_item(dsql, "cc-3", "cl-closure", "Handover pack", state="complete")
    _seed_checklist_item(dsql, "cc-4", "cl-closure", "Nice to have", mandatory=False)
    response = _patch(
        writes.patch_customer_project_handler,
        f"{BASE_PATH}/customerProject/{project_id}",
        {"state": "closed"},
    )
    assert response["statusCode"] == 409
    body = json.loads(response["body"])
    assert body["reason"] == "OpenMandatoryClosureItems"
    open_items = body["openItems"]
    assert {item["id"]: item["label"] for item in open_items} == {
        "cc-1": "Supplier invoice clearance",
        "cc-2": "Final site sign-off",
    }
    assert all(item["mandatory"] is True for item in open_items)
    message = body["message"]
    assert message.startswith("Closure refused: open mandatory closure items:")
    for expected in (
        "cc-1",
        "Supplier invoice clearance",
        "cc-2",
        "Final site sign-off",
    ):
        assert expected in message
    # The open-items refusal precedes the missing-acceptance check.
    assert "customer acceptance" not in message.lower()
    row = db.transaction(
        lambda conn: repository.get_project_by_id(conn, project_id),
        provider=deps.get_provider(),
    )
    assert row is not None and row["state"] == "active"
    assert publisher.published == []


def test_close_with_complete_items_but_no_acceptance_is_409_missing_acceptance(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """Scenario: Closure is refused when no customer acceptance record exists.

    All mandatory closure items are complete — even the reserved
    ``customerAcceptance`` item — but the gate checks the acceptance record
    itself: 409 ``MissingCustomerAcceptance`` naming the missing acceptance;
    the project stays active and no event is published."""
    as_caller(ADMIN)
    _seed_checklist(dsql, "cl-closure", project_id, "closure")
    _seed_checklist_item(
        dsql,
        "ci-acc",
        "cl-closure",
        "Customer acceptance",
        state="complete",
        item_key="customerAcceptance",
    )
    _seed_checklist_item(
        dsql, "ci-inv", "cl-closure", "Supplier invoice clearance", state="complete"
    )
    response = _patch(
        writes.patch_customer_project_handler,
        f"{BASE_PATH}/customerProject/{project_id}",
        {"state": "closed"},
    )
    assert response["statusCode"] == 409
    body = json.loads(response["body"])
    assert body["reason"] == "MissingCustomerAcceptance"
    assert "customer acceptance" in body["message"].lower()
    assert "openItems" not in body
    row = db.transaction(
        lambda conn: repository.get_project_by_id(conn, project_id),
        provider=deps.get_provider(),
    )
    assert row is not None and row["state"] == "active"
    assert publisher.published == []


def test_close_succeeds_with_complete_checklist_and_captured_acceptance(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """Scenario: Closure succeeds when the checklist is complete and acceptance
    is captured — 200, state closed, exactly one state-change event."""
    as_caller(ADMIN)
    _seed_checklist(dsql, "cl-closure", project_id, "closure")
    _seed_checklist_item(
        dsql,
        "ci-acc",
        "cl-closure",
        "Customer acceptance",
        state="complete",
        item_key="customerAcceptance",
    )
    _seed_acceptance(dsql, project_id)
    response = _patch(
        writes.patch_customer_project_handler,
        f"{BASE_PATH}/customerProject/{project_id}",
        {"state": "closed"},
        key="k-close",
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["state"] == "closed"
    assert len(publisher.published) == 1
    envelope = publisher.published[0]
    assert (
        envelope["type"] == "galaxy.project-management.CustomerProjectStateChangeEvent"
    )
    assert envelope["subject"] == project_id
    assert envelope["data"]["event"]["customerProject"]["state"] == "closed"
    row = db.transaction(
        lambda conn: repository.get_project_by_id(conn, project_id),
        provider=deps.get_provider(),
    )
    assert row is not None and row["state"] == "closed"


def test_patch_closed_project_is_409_project_closed(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """Scenario: Closed project rejects mutations — PATCH project (any field,
    including a redundant state: closed) is 409 ``ProjectClosed``, the project
    is unchanged and no event is published."""
    as_caller(ADMIN)
    _close_project(project_id)
    for key, payload in (
        ("k-rename", {"name": "Renamed"}),
        ("k-close-again", {"state": "closed"}),
    ):
        response = _patch(
            writes.patch_customer_project_handler,
            f"{BASE_PATH}/customerProject/{project_id}",
            payload,
            key=key,
        )
        assert response["statusCode"] == 409
        body = json.loads(response["body"])
        assert body["reason"] == "ProjectClosed"
        assert "closed" in body["message"]
    row = db.transaction(
        lambda conn: repository.get_project_by_id(conn, project_id),
        provider=deps.get_provider(),
    )
    assert row is not None
    assert row["name"] == "Acme rollout"
    assert row["state"] == "closed"
    assert publisher.published == []


def test_create_task_on_closed_project_is_409_project_closed(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """Scenario: Closed project rejects mutations — task create is 409
    ``ProjectClosed``; no task is written and no event is published."""
    as_caller(PM)
    _close_project(project_id)
    response = _post(
        writes.create_project_task_handler,
        f"{BASE_PATH}/projectTask",
        {"customerProjectId": project_id, "title": "Blocked", "owner": "pm-1"},
    )
    assert response["statusCode"] == 409
    assert json.loads(response["body"])["reason"] == "ProjectClosed"
    assert dsql.tables.get("project_task", []) == []
    assert publisher.published == []


def test_patch_task_on_closed_project_is_409_project_closed(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """Scenario: Closed project rejects mutations — task patch (field and
    status) is 409 ``ProjectClosed``; the task is unchanged, no new event."""
    as_caller(PM)
    created = _post(
        writes.create_project_task_handler,
        f"{BASE_PATH}/projectTask",
        {"customerProjectId": project_id, "title": "Survey site", "owner": "pm-1"},
    )
    task_id = json.loads(created["body"])["id"]
    assert len(publisher.published) == 1
    _close_project(project_id)
    response = _patch(
        writes.patch_project_task_handler,
        f"{BASE_PATH}/projectTask/{task_id}",
        {"title": "Renamed", "status": "completed"},
        key="k-patch",
    )
    assert response["statusCode"] == 409
    assert json.loads(response["body"])["reason"] == "ProjectClosed"
    row = db.transaction(
        lambda conn: repository.get_task_by_id(conn, task_id),
        provider=deps.get_provider(),
    )
    assert row is not None
    assert row["title"] == "Survey site"
    assert row["status"] == "open"
    assert len(publisher.published) == 1


def test_create_ra_item_on_closed_project_is_409_project_closed(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """Scenario: Closed project rejects mutations — RAID create on a closed
    project is 409 ``ProjectClosed``; no item is written, no event."""
    as_caller(PM)
    _close_project(project_id)
    response = _post(
        writes.create_ra_item_handler,
        f"{BASE_PATH}/raItem",
        {
            "customerProjectId": project_id,
            "raType": "risk",
            "title": "Blocked",
            "owner": "pm-1",
        },
    )
    assert response["statusCode"] == 409
    assert json.loads(response["body"])["reason"] == "ProjectClosed"
    assert dsql.tables.get("project_ra_item", []) == []
    assert publisher.published == []


def test_patch_ra_item_on_closed_project_is_409_project_closed(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """Scenario: Closed project rejects mutations — RAID patch on a closed
    project is 409 ``ProjectClosed``; the item is unchanged, no new event."""
    as_caller(PM)
    created = _post(
        writes.create_ra_item_handler,
        f"{BASE_PATH}/raItem",
        {
            "customerProjectId": project_id,
            "raType": "risk",
            "title": "Cabling risk",
            "owner": "pm-1",
        },
    )
    item_id = json.loads(created["body"])["id"]
    assert len(publisher.published) == 1
    _close_project(project_id)
    response = _patch(
        writes.patch_ra_item_handler,
        f"{BASE_PATH}/raItem/{item_id}",
        {"title": "Renamed"},
        key="k-patch",
    )
    assert response["statusCode"] == 409
    assert json.loads(response["body"])["reason"] == "ProjectClosed"
    row = db.transaction(
        lambda conn: repository.get_ra_item_by_id(conn, item_id),
        provider=deps.get_provider(),
    )
    assert row is not None and row["title"] == "Cabling risk"
    assert len(publisher.published) == 1


# --------------------------------------------------------------------------
# raItem: "Risk is raised and closed"
# --------------------------------------------------------------------------


def test_risk_is_raised_and_closed(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    as_caller(PM)
    created = _post(
        writes.create_ra_item_handler,
        f"{BASE_PATH}/raItem",
        {
            "customerProjectId": project_id,
            "raType": "risk",
            "title": "Cabling risk",
            "owner": "pm-1",
        },
    )
    assert created["statusCode"] == 201
    body = json.loads(created["body"])
    assert body["status"] == "open"
    item_id = body["id"]
    # The creation transition is recorded server-side (no ``from``).
    assert len(body["transitions"]) == 1
    assert body["transitions"][0]["to"] == "open"
    assert body["transitions"][0]["by"] == PM.subject
    assert "at" in body["transitions"][0]
    # Creation publishes exactly one RaItemStateChangeEvent.
    assert len(publisher.published) == 1
    assert (
        publisher.published[0]["type"]
        == "galaxy.project-management.RaItemStateChangeEvent"
    )

    # Close it (open → closed — the spec's forward skip).
    closed = _patch(
        writes.patch_ra_item_handler,
        f"{BASE_PATH}/raItem/{item_id}",
        {"status": "closed"},
        key="k-2",
    )
    assert closed["statusCode"] == 200
    body = json.loads(closed["body"])
    assert body["status"] == "closed"
    # Both transitions recorded with timestamps.
    assert len(body["transitions"]) == 2
    assert body["transitions"][1]["from"] == "open"
    assert body["transitions"][1]["to"] == "closed"
    assert body["transitions"][1]["by"] == PM.subject
    assert "at" in body["transitions"][1]
    assert len(publisher.published) == 2


def test_terminal_status_patch_is_409(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """T10: a terminal status rejects any further transition (409, resource
    unchanged, no event)."""
    as_caller(PM)
    created = _post(
        writes.create_ra_item_handler,
        f"{BASE_PATH}/raItem",
        {
            "customerProjectId": project_id,
            "raType": "issue",
            "title": "Issue",
            "owner": "pm-1",
        },
    )
    item_id = json.loads(created["body"])["id"]
    _patch(
        writes.patch_ra_item_handler,
        f"{BASE_PATH}/raItem/{item_id}",
        {"status": "closed"},
        key="k-2",
    )
    response = _patch(
        writes.patch_ra_item_handler,
        f"{BASE_PATH}/raItem/{item_id}",
        {"status": "open"},
        key="k-3",
    )
    assert response["statusCode"] == 409
    body = json.loads(response["body"])
    assert body["reason"] == "StateConflict"
    # The resource is unchanged.
    row = db.transaction(
        lambda conn: repository.get_ra_item_by_id(conn, item_id),
        provider=deps.get_provider(),
    )
    assert row is not None
    assert row["status"] == "closed"
    # No event for the rejected transition.
    assert len(publisher.published) == 2


def test_create_ra_item_with_non_open_status_is_rejected(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """T10: a create cannot skip the state machine."""
    as_caller(PM)
    response = _post(
        writes.create_ra_item_handler,
        f"{BASE_PATH}/raItem",
        {
            "customerProjectId": project_id,
            "raType": "risk",
            "title": "x",
            "owner": "pm-1",
            "status": "closed",
        },
    )
    assert response["statusCode"] == 400
    assert publisher.published == []


def test_create_ra_item_for_missing_project_is_404(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    response = _post(
        writes.create_ra_item_handler,
        f"{BASE_PATH}/raItem",
        {
            "customerProjectId": str(uuid.uuid4()),
            "raType": "risk",
            "title": "x",
            "owner": "pm-1",
        },
    )
    assert response["statusCode"] == 404
    assert publisher.published == []


def test_ra_item_duplicate_creation_is_idempotent(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """The spec's "Duplicate creation is idempotent" for a RAID item."""
    as_caller(PM)
    body = {
        "customerProjectId": project_id,
        "raType": "risk",
        "title": "Risk",
        "owner": "pm-1",
    }
    first = _post(writes.create_ra_item_handler, f"{BASE_PATH}/raItem", body)
    second = _post(writes.create_ra_item_handler, f"{BASE_PATH}/raItem", body)
    assert first["statusCode"] == 201
    assert second["body"] == first["body"]

    def count(conn: Any) -> int:
        return len(conn.tables["project_ra_item"])

    assert db.transaction(count, provider=deps.get_provider()) == 1


# --------------------------------------------------------------------------
# projectTask: "Task is assigned and completed"
# --------------------------------------------------------------------------


def test_task_is_assigned_and_completed(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    as_caller(PM)
    created = _post(
        writes.create_project_task_handler,
        f"{BASE_PATH}/projectTask",
        {
            "customerProjectId": project_id,
            "title": "Survey site",
            "owner": "pm-1",
            "dueDate": "2027-01-15T00:00:00+00:00",
        },
    )
    assert created["statusCode"] == 201
    body = json.loads(created["body"])
    assert body["owner"] == "pm-1"
    assert body["dueDate"].startswith("2027-01-15")
    task_id = body["id"]

    completed = _patch(
        writes.patch_project_task_handler,
        f"{BASE_PATH}/projectTask/{task_id}",
        {"status": "completed"},
        key="k-2",
    )
    assert completed["statusCode"] == 200
    body = json.loads(completed["body"])
    assert body["status"] == "completed"
    # Timestamps for both transitions.
    assert len(body["transitions"]) == 2
    assert all("at" in entry for entry in body["transitions"])
    assert len(publisher.published) == 2
    assert (
        publisher.published[1]["type"]
        == "galaxy.project-management.ProjectTaskStateChangeEvent"
    )


def test_task_terminal_status_patch_is_409(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    as_caller(PM)
    created = _post(
        writes.create_project_task_handler,
        f"{BASE_PATH}/projectTask",
        {"customerProjectId": project_id, "title": "t", "owner": "pm-1"},
    )
    task_id = json.loads(created["body"])["id"]
    _patch(
        writes.patch_project_task_handler,
        f"{BASE_PATH}/projectTask/{task_id}",
        {"status": "completed"},
        key="k-2",
    )
    response = _patch(
        writes.patch_project_task_handler,
        f"{BASE_PATH}/projectTask/{task_id}",
        {"status": "open"},
        key="k-3",
    )
    assert response["statusCode"] == 409


def test_task_non_patchable_field_is_rejected(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    as_caller(PM)
    created = _post(
        writes.create_project_task_handler,
        f"{BASE_PATH}/projectTask",
        {"customerProjectId": project_id, "title": "t", "owner": "pm-1"},
    )
    task_id = json.loads(created["body"])["id"]
    response = _patch(
        writes.patch_project_task_handler,
        f"{BASE_PATH}/projectTask/{task_id}",
        {"customerProjectId": str(uuid.uuid4())},
        key="k-2",
    )
    assert response["statusCode"] == 400
    assert "customerProjectId" in json.loads(response["body"])["message"]


# --------------------------------------------------------------------------
# m-2758 — ProjectTaskCreate.owner optional/nullable; PATCH owner clear
# --------------------------------------------------------------------------


def _set_project_owner(project_id: str, owner: str) -> None:
    """Give a project fixture an owner (the PM-workspace default-owner source)."""

    def work(conn: Any) -> None:
        conn.execute(
            "UPDATE project_customer_project SET owner_user_id = %s WHERE id = %s",
            (owner, project_id),
        )

    db.transaction(work, provider=deps.get_provider())


def test_create_task_without_owner_on_unassigned_project_has_no_owner(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """Contract › ProjectTaskCreate: owner is optional; an unassigned project
    yields an owner-less task (m-2758)."""
    as_caller(PM)
    created = _post(
        writes.create_project_task_handler,
        f"{BASE_PATH}/projectTask",
        {
            "customerProjectId": project_id,
            "title": "Ownerless task",
            "status": "open",
            "dueDate": "2027-01-15T00:00:00+00:00",
        },
    )
    assert created["statusCode"] == 201
    body = json.loads(created["body"])
    assert body["owner"] is None
    row = db.transaction(
        lambda conn: repository.get_task_by_id(conn, body["id"]),
        provider=deps.get_provider(),
    )
    assert row is not None
    assert row["owner"] is None
    assert len(publisher.published) == 1
    assert (
        publisher.published[0]["type"]
        == "galaxy.project-management.ProjectTaskStateChangeEvent"
    )


def test_create_task_with_null_owner_on_unassigned_project_has_no_owner(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """The contract type is [string, null]: an explicit null owner is accepted
    and yields an owner-less task on an unassigned project (m-2758)."""
    as_caller(PM)
    created = _post(
        writes.create_project_task_handler,
        f"{BASE_PATH}/projectTask",
        {"customerProjectId": project_id, "title": "Null owner", "owner": None},
    )
    assert created["statusCode"] == 201
    body = json.loads(created["body"])
    assert body["owner"] is None


def test_create_task_without_owner_defaults_to_project_manager(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """An absent owner defaults to the project's current project manager
    (PM-workspace rule; m-2758)."""
    _set_project_owner(project_id, "user-pm")
    as_caller(PM)
    created = _post(
        writes.create_project_task_handler,
        f"{BASE_PATH}/projectTask",
        {"customerProjectId": project_id, "title": "Defaulted task"},
    )
    assert created["statusCode"] == 201
    body = json.loads(created["body"])
    assert body["owner"] == "user-pm"
    row = db.transaction(
        lambda conn: repository.get_task_by_id(conn, body["id"]),
        provider=deps.get_provider(),
    )
    assert row is not None
    assert row["owner"] == "user-pm"


def test_create_task_with_empty_owner_is_rejected(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """minLength 1: a supplied empty owner is still a 400; no task is written."""
    as_caller(PM)
    for index, value in enumerate(("", "   ")):
        response = _post(
            writes.create_project_task_handler,
            f"{BASE_PATH}/projectTask",
            {"customerProjectId": project_id, "title": "x", "owner": value},
            key=f"k-empty-{index}",
        )
        assert response["statusCode"] == 400
    assert publisher.published == []
    assert dsql.tables.get("project_task", []) == []


def test_patch_task_owner_null_clears_the_owner(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """Contract › ProjectTaskPatch: owner null returns the task to the open
    pool (clears the owner); one ProjectTaskAssignmentChangeEvent is emitted
    with ownerUserId null (m-2758)."""
    as_caller(PM)
    created = _post(
        writes.create_project_task_handler,
        f"{BASE_PATH}/projectTask",
        {"customerProjectId": project_id, "title": "Assigned task", "owner": "pm-1"},
    )
    task_id = json.loads(created["body"])["id"]
    cleared = _patch(
        writes.patch_project_task_handler,
        f"{BASE_PATH}/projectTask/{task_id}",
        {"owner": None},
        key="k-clear",
    )
    assert cleared["statusCode"] == 200
    assert json.loads(cleared["body"])["owner"] is None
    row = db.transaction(
        lambda conn: repository.get_task_by_id(conn, task_id),
        provider=deps.get_provider(),
    )
    assert row is not None
    assert row["owner"] is None

    events = [
        env
        for env in publisher.published
        if env["type"] == "galaxy.project-management.ProjectTaskAssignmentChangeEvent"
    ]
    assert len(events) == 1
    event_body = events[0]["data"]["event"]
    assert event_body["ownerUserId"] is None
    assert event_body["previousOwnerUserId"] == "pm-1"

    actions = dsql.tables["project_task_action"]
    assert len(actions) == 1
    assert actions[0]["action"] == "transfer"
    assert actions[0]["actor_user_id"] == PM.subject
    assert actions[0]["previous_owner"] == "pm-1"
    assert actions[0]["new_owner"] is None


def test_patch_task_owner_absent_keeps_the_current_owner(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """Merge-patch: an absent owner keeps the current owner."""
    as_caller(PM)
    created = _post(
        writes.create_project_task_handler,
        f"{BASE_PATH}/projectTask",
        {"customerProjectId": project_id, "title": "Task", "owner": "pm-1"},
    )
    task_id = json.loads(created["body"])["id"]
    patched = _patch(
        writes.patch_project_task_handler,
        f"{BASE_PATH}/projectTask/{task_id}",
        {"title": "Renamed"},
        key="k-rename",
    )
    assert patched["statusCode"] == 200
    assert json.loads(patched["body"])["owner"] == "pm-1"
    # The owner did not change → no assignment event.
    assert not any(
        env["type"] == "galaxy.project-management.ProjectTaskAssignmentChangeEvent"
        for env in publisher.published
    )


def test_patch_task_without_owner_on_ownerless_task_keeps_null_owner(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """Merge-patch on an ownerless task: an absent owner leaves it null (never
    coerces None to the string 'None')."""
    as_caller(PM)
    created = _post(
        writes.create_project_task_handler,
        f"{BASE_PATH}/projectTask",
        {"customerProjectId": project_id, "title": "Ownerless task"},
    )
    assert created["statusCode"] == 201
    task_id = json.loads(created["body"])["id"]
    patched = _patch(
        writes.patch_project_task_handler,
        f"{BASE_PATH}/projectTask/{task_id}",
        {"title": "Renamed"},
        key="k-rename",
    )
    assert patched["statusCode"] == 200
    assert json.loads(patched["body"])["owner"] is None


def test_patch_task_owner_change_records_action_and_publishes_assignment_event(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """Contract › ProjectTaskPatch.owner: an owner change through PATCH is
    recorded with actor and timestamp and publishes exactly one
    ProjectTaskAssignmentChangeEvent (like the transfer command)."""
    as_caller(PM)
    created = _post(
        writes.create_project_task_handler,
        f"{BASE_PATH}/projectTask",
        {"customerProjectId": project_id, "title": "Task", "owner": "pm-1"},
    )
    task_id = json.loads(created["body"])["id"]
    patched = _patch(
        writes.patch_project_task_handler,
        f"{BASE_PATH}/projectTask/{task_id}",
        {"owner": "pm-3"},
        key="k-assign",
    )
    assert patched["statusCode"] == 200
    assert json.loads(patched["body"])["owner"] == "pm-3"

    actions = dsql.tables["project_task_action"]
    assert len(actions) == 1
    assert actions[0]["action"] == "transfer"
    assert actions[0]["actor_user_id"] == PM.subject
    assert actions[0]["previous_owner"] == "pm-1"
    assert actions[0]["new_owner"] == "pm-3"

    events = [
        env
        for env in publisher.published
        if env["type"] == "galaxy.project-management.ProjectTaskAssignmentChangeEvent"
    ]
    assert len(events) == 1
    assert events[0]["subject"] == task_id
    event_body = events[0]["data"]["event"]
    assert event_body["action"] == "reassigned"
    assert event_body["previousOwnerUserId"] == "pm-1"
    assert event_body["ownerUserId"] == "pm-3"
    assert event_body["actorUserId"] == PM.subject


# --------------------------------------------------------------------------
# Fail-closed writes
# --------------------------------------------------------------------------


def test_policy_unavailable_write_fails_closed_503(
    as_caller: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """T2: VP unavailable on a write → 503, nothing written, no event."""
    from conftest import FakePolicyClient

    deps.set_vp_client(FakePolicyClient(raises=RuntimeError("VP down")))
    as_caller(PM)
    response = _post(
        writes.create_ra_item_handler,
        f"{BASE_PATH}/raItem",
        {
            "customerProjectId": project_id,
            "raType": "risk",
            "title": "x",
            "owner": "pm-1",
        },
    )
    assert response["statusCode"] == 503
    body = json.loads(response["body"])
    assert body["reason"] == "PolicyServiceUnavailable"

    def count(conn: Any) -> int:
        return len(conn.tables.get("project_ra_item", []))

    assert db.transaction(count, provider=deps.get_provider()) == 0
    assert publisher.published == []


# --------------------------------------------------------------------------
# RC-1 — merge-patch null vs absent (dueDate clears; null on non-nullable → 400)
# --------------------------------------------------------------------------


def test_patch_due_date_null_clears_the_due_date(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """An explicit ``dueDate: null`` clears the due date (the contract's
    ``type: [string, "null"]``); an absent ``dueDate`` keeps it (RC-1)."""
    as_caller(PM)
    created = _post(
        writes.create_ra_item_handler,
        f"{BASE_PATH}/raItem",
        {
            "customerProjectId": project_id,
            "raType": "risk",
            "title": "Cabling risk",
            "owner": "pm-1",
            "dueDate": "2027-01-15T00:00:00+00:00",
        },
    )
    assert created["statusCode"] == 201
    item_id = json.loads(created["body"])["id"]

    # Absent dueDate → the current value is kept.
    renamed = _patch(
        writes.patch_ra_item_handler,
        f"{BASE_PATH}/raItem/{item_id}",
        {"title": "Cabling risk v2"},
        key="k-2",
    )
    assert renamed["statusCode"] == 200
    assert json.loads(renamed["body"])["dueDate"].startswith("2027-01-15")

    # Explicit null → cleared (the attribute drops out of the resource).
    cleared = _patch(
        writes.patch_ra_item_handler,
        f"{BASE_PATH}/raItem/{item_id}",
        {"dueDate": None},
        key="k-3",
    )
    assert cleared["statusCode"] == 200
    assert "dueDate" not in json.loads(cleared["body"])


def test_patch_explicit_null_on_non_nullable_field_is_400(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """A non-nullable patchable field set to explicit null is a 400 naming
    it — never a silent no-op (RC-1)."""
    as_caller(PM)
    created = _post(
        writes.create_ra_item_handler,
        f"{BASE_PATH}/raItem",
        {
            "customerProjectId": project_id,
            "raType": "risk",
            "title": "Cabling risk",
            "owner": "pm-1",
        },
    )
    item_id = json.loads(created["body"])["id"]

    for field in ("title", "description", "owner"):
        response = _patch(
            writes.patch_ra_item_handler,
            f"{BASE_PATH}/raItem/{item_id}",
            {field: None},
            key=f"k-{field}",
        )
        assert response["statusCode"] == 400, field
        assert field in json.loads(response["body"])["message"]

    # The same for the customerProject patch (name/description/state).
    response = _patch(
        writes.patch_customer_project_handler,
        f"{BASE_PATH}/customerProject/{project_id}",
        {"name": None},
        key="k-name-null",
    )
    assert response["statusCode"] == 400
    assert "name" in json.loads(response["body"])["message"]


# --------------------------------------------------------------------------
# S-2 — _actor() fails closed (never "anonymous")
# --------------------------------------------------------------------------


def test_actor_without_caller_fails_closed() -> None:
    """S-2: a missing principal is a 401, never a silent ``"anonymous"`` —
    the transitions audit trail must never attribute a write to nobody."""
    from galaxy_common import TmfApiError, TmfErrorKind

    with pytest.raises(TmfApiError) as excinfo:
        writes._actor()
    assert excinfo.value.kind is TmfErrorKind.AUTHENTICATION
    assert excinfo.value.reason == "MissingToken"
