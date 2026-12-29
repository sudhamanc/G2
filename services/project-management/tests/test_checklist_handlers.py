"""Handler tests for the revised-spec closure template invariant and template
selection (task 4.8).

- ``create_project_checklist_template`` / ``patch_project_checklist_template``
  validate that a ``kind = closure`` template carries a mandatory
  ``customerAcceptance`` item (400 ``ClosureAcceptanceItemRequired``, nothing
  written, no audit row, no event); the update re-validates the stored items.
- Manual project creation selects the lowest-priority active template by
  default, instantiates no checklist when no active template of a kind exists,
  and answers 404 with no project created for an unknown or wrong-kind explicit
  template id.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from galaxy_common.auth import Caller, use_caller
from galaxy_common.handler import TmfRequest, parse_request
from galaxy_common.policy import IsAuthorizedResult
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError

from project_management import deps
from project_management.assignment import list_project_assignment_rule
from project_management.checklists import (
    complete_project_checklist_item_handler,
    create_project_checklist_template,
    delete_project_acceptance_handler,
    get_project_acceptance,
    get_project_checklist_item,
    list_project_acceptance,
    list_project_checklist,
    list_project_checklist_item,
    list_project_checklist_template,
    patch_project_acceptance_handler,
    patch_project_checklist_template,
)
from project_management.config import BASE_PATH
from project_management.workspace import list_overdue_task
from project_management.writes import create_customer_project

NOW = datetime(2026, 12, 14, 9, 0, 0, tzinfo=UTC)
ADMIN = Caller(kind="user", subject="user-admin", roles=("admin",))
PM = Caller(kind="user", subject="user-pm", roles=("customerProjectManager",))
PM2 = Caller(kind="user", subject="user-pm2", roles=("customerProjectManager",))
PGM = Caller(kind="user", subject="user-pgm", roles=("programManager",))
CUSTOMER = "c-1"
TEMPLATE_LOW = "e5f6a7b8-0000-4000-8000-000000000101"
TEMPLATE_HIGH = "e5f6a7b8-0000-4000-8000-000000000102"
TEMPLATE_CLOSURE = "e5f6a7b8-0000-4000-8000-000000000103"
TEMPLATE_LEGACY = "e5f6a7b8-0000-4000-8000-000000000104"
TEMPLATE_INACTIVE = "e5f6a7b8-0000-4000-8000-000000000105"
UNKNOWN_TEMPLATE = "e5f6a7b8-0000-4000-8000-000000000999"
PROJECT_ID = "b1c2d3e4-0000-4000-8000-000000000011"
OTHER_PROJECT_ID = "b1c2d3e4-0000-4000-8000-000000000012"
CLOSURE_CHECKLIST_ID = "a6b7c8d9-0000-4000-8000-000000000011"
HANDOFF_CHECKLIST_ID = "a6b7c8d9-0000-4000-8000-000000000012"
ACCEPTANCE_ITEM_ID = "c3d4e5f6-0000-4000-8000-000000000011"
ACCEPTANCE_ID = "b7c8d9e0-0000-4000-8000-000000000011"
OTHER_ACCEPTANCE_ID = "b7c8d9e0-0000-4000-8000-000000000012"
OTHER_CHECKLIST_ID = "a6b7c8d9-0000-4000-8000-000000000021"
OTHER_ITEM_ID = "c3d4e5f6-0000-4000-8000-000000000021"


def _request(
    method: str, path: str, *, body: Any = None, query: str = ""
) -> TmfRequest:
    return parse_request(
        make_api_event(method=method, path=path, body=body, query_string=query)
    )


def _invoke(
    handler: Any,
    method: str,
    path: str,
    *,
    body: Any = None,
    key: str | None = None,
) -> dict[str, Any]:
    headers = {"Idempotency-Key": key} if key is not None else {}
    return handler(
        make_api_event(method=method, path=path, headers=headers, body=body), None
    )


def _project_row(
    project_id: str,
    *,
    customer: str = CUSTOMER,
    owner: str | None = "user-pm",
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


def _checklist_row(checklist_id: str, project_id: str, kind: str) -> dict[str, Any]:
    return {
        "id": checklist_id,
        "customer_project_id": project_id,
        "kind": kind,
        "template_id": None,
        "created_at": NOW,
    }


def _acceptance_item_row(
    item_id: str,
    checklist_id: str,
    *,
    item_key: str | None = "customerAcceptance",
) -> dict[str, Any]:
    return {
        "id": item_id,
        "project_checklist_id": checklist_id,
        "template_item_id": None,
        "item_key": item_key,
        "label": "Customer acceptance",
        "mandatory": True,
        "state": "open",
        "assigned_to_user_id": None,
        "completed_by_user_id": None,
        "completed_at": None,
        "created_at": NOW,
    }


def _acceptance_row(
    acceptance_id: str,
    project_id: str,
    *,
    accepted_by: str = "user-pm",
    evidence: str = "ev-1",
) -> dict[str, Any]:
    return {
        "id": acceptance_id,
        "customer_project_id": project_id,
        "accepted_by_user_id": accepted_by,
        "accepted_at": NOW,
        "evidence_reference": evidence,
    }


def _template_row(
    template_id: str,
    kind: str,
    *,
    priority: int = 0,
    active: bool = True,
    name: str | None = None,
) -> dict[str, Any]:
    return {
        "id": template_id,
        "kind": kind,
        "name": name or f"{kind} template",
        "priority": priority,
        "active": active,
        "created_at": NOW,
        "updated_at": NOW,
    }


def _template_item_row(
    item_id: str,
    template_id: str,
    label: str,
    *,
    mandatory: bool = False,
    item_key: str | None = None,
    position: int = 0,
) -> dict[str, Any]:
    return {
        "id": item_id,
        "template_id": template_id,
        "label": label,
        "mandatory": mandatory,
        "item_key": item_key,
        "default_owner_user_id": None,
        "document_type_binding": None,
        "position": position,
    }


# --------------------------------------------------------------------------
# Template CRUD — closure invariant (create and update)
# --------------------------------------------------------------------------


def test_closure_template_create_without_acceptance_item_is_400(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    body = {
        "kind": "closure",
        "name": "Bad closure",
        "priority": 1,
        "active": True,
        "items": [{"label": "Supplier invoice clearance", "mandatory": True}],
    }
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        create_project_checklist_template(
            _request("POST", f"{BASE_PATH}/projectChecklistTemplate", body=body)
        )
    assert exc_info.value.kind.value == 400
    assert exc_info.value.reason == "ClosureAcceptanceItemRequired"
    # Nothing created, no audit row, no event.
    assert dsql.tables.get("project_checklist_template", []) == []
    assert dsql.tables.get("project_checklist_template_item", []) == []
    assert dsql.tables.get("identity_audit_entry", []) == []
    assert publisher.published == []


def test_closure_template_create_with_acceptance_item_is_201(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    body = {
        "kind": "closure",
        "name": "Standard closure",
        "priority": 1,
        "active": True,
        "items": [
            {
                "label": "Customer acceptance",
                "mandatory": True,
                "itemKey": "customerAcceptance",
            },
            {"label": "Supplier invoice clearance", "mandatory": True},
        ],
    }
    with use_caller(ADMIN):
        resp = create_project_checklist_template(
            _request("POST", f"{BASE_PATH}/projectChecklistTemplate", body=body)
        )
    assert resp.status == 201
    assert resp.body["kind"] == "closure"
    assert [item["label"] for item in resp.body["items"]] == [
        "Customer acceptance",
        "Supplier invoice clearance",
    ]
    assert [item["mandatory"] for item in resp.body["items"]] == [True, True]
    # The reserved item key is stored (camelCase itemKey → item_key).
    stored_items = dsql.tables["project_checklist_template_item"]
    assert [row["item_key"] for row in stored_items] == ["customerAcceptance", None]
    assert len(dsql.tables["project_checklist_template"]) == 1
    assert any(
        row.get("action") == "template.create"
        for row in dsql.tables.get("identity_audit_entry", [])
    )
    assert publisher.published == []


def test_handoff_template_create_needs_no_acceptance_item(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    body = {
        "kind": "handoff",
        "name": "Standard handoff",
        "items": [{"label": "Confirm access", "mandatory": True}],
    }
    with use_caller(ADMIN):
        resp = create_project_checklist_template(
            _request("POST", f"{BASE_PATH}/projectChecklistTemplate", body=body)
        )
    assert resp.status == 201
    assert resp.body["kind"] == "handoff"


def test_closure_template_update_without_acceptance_item_is_400_unchanged(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    # A legacy closure template lacking the mandatory customerAcceptance item.
    dsql.seed(
        "project_checklist_template",
        [_template_row(TEMPLATE_LEGACY, "closure", priority=1, name="Legacy closure")],
    )
    dsql.seed(
        "project_checklist_template_item",
        [
            _template_item_row(
                "ti-legacy",
                TEMPLATE_LEGACY,
                "Supplier invoice clearance",
                mandatory=True,
            )
        ],
    )
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        patch_project_checklist_template(
            _request(
                "PATCH",
                f"{BASE_PATH}/projectChecklistTemplate/{TEMPLATE_LEGACY}",
                body={"name": "Renamed closure", "active": False},
            )
        )
    assert exc_info.value.kind.value == 400
    assert exc_info.value.reason == "ClosureAcceptanceItemRequired"
    # Nothing changed: name/active intact, no update audit row, no event.
    row = dsql.tables["project_checklist_template"][0]
    assert row["name"] == "Legacy closure"
    assert row["active"] is True
    assert not any(
        entry.get("action") == "template.update"
        for entry in dsql.tables.get("identity_audit_entry", [])
    )
    assert publisher.published == []


# --------------------------------------------------------------------------
# Manual project creation — template selection
# --------------------------------------------------------------------------


def test_project_create_defaults_to_lowest_priority_active_template(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    dsql.seed(
        "project_checklist_template",
        [
            _template_row(TEMPLATE_HIGH, "handoff", priority=10, name="High priority"),
            _template_row(TEMPLATE_LOW, "handoff", priority=5, name="Low priority"),
        ],
    )
    dsql.seed(
        "project_checklist_template_item",
        [
            _template_item_row("ti-low", TEMPLATE_LOW, "Low item", mandatory=True),
            _template_item_row("ti-high", TEMPLATE_HIGH, "High item", mandatory=True),
        ],
    )
    with use_caller(ADMIN):
        resp = create_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject",
                body={"customerExternalId": CUSTOMER, "name": "Acme"},
            )
        )
    assert resp.status == 201
    checklists = dsql.tables["project_checklist"]
    assert len(checklists) == 1
    assert checklists[0]["kind"] == "handoff"
    assert checklists[0]["template_id"] == TEMPLATE_LOW  # lowest priority default
    items = dsql.tables["project_checklist_item"]
    assert [item["label"] for item in items] == ["Low item"]
    assert items[0]["state"] == "open"


def test_project_create_with_no_active_template_creates_no_checklist(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    dsql.seed(
        "project_checklist_template",
        [_template_row(TEMPLATE_INACTIVE, "handoff", active=False)],
    )
    dsql.seed(
        "project_checklist_template_item",
        [_template_item_row("ti-inactive", TEMPLATE_INACTIVE, "Inactive item")],
    )
    with use_caller(ADMIN):
        resp = create_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject",
                body={"customerExternalId": CUSTOMER, "name": "Acme"},
            )
        )
    assert resp.status == 201
    assert len(dsql.tables["project_customer_project"]) == 1
    assert dsql.tables.get("project_checklist", []) == []
    assert dsql.tables.get("project_checklist_item", []) == []


def test_project_create_with_unknown_explicit_template_is_404_no_project(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        create_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject",
                body={
                    "customerExternalId": CUSTOMER,
                    "name": "Acme",
                    "handoffTemplateId": UNKNOWN_TEMPLATE,
                },
            )
        )
    assert exc_info.value.kind.value == 404
    assert exc_info.value.reason == "NotFound"
    # No project created, no checklist, no event.
    assert dsql.tables.get("project_customer_project", []) == []
    assert dsql.tables.get("project_checklist", []) == []
    assert publisher.published == []


def test_project_create_with_wrong_kind_explicit_template_is_404_no_project(
    dsql: Any, vp: Any, publisher: Any
) -> None:
    # A closure template id passed as handoffTemplateId → 404, no project.
    dsql.seed(
        "project_checklist_template",
        [_template_row(TEMPLATE_CLOSURE, "closure", priority=1)],
    )
    dsql.seed(
        "project_checklist_template_item",
        [
            _template_item_row(
                "ti-acc",
                TEMPLATE_CLOSURE,
                "Customer acceptance",
                mandatory=True,
                item_key="customerAcceptance",
            )
        ],
    )
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        create_customer_project(
            _request(
                "POST",
                f"{BASE_PATH}/customerProject",
                body={
                    "customerExternalId": CUSTOMER,
                    "name": "Acme",
                    "handoffTemplateId": TEMPLATE_CLOSURE,
                },
            )
        )
    assert exc_info.value.kind.value == 404
    assert exc_info.value.reason == "NotFound"
    assert dsql.tables.get("project_customer_project", []) == []
    assert dsql.tables.get("project_checklist", []) == []
    assert publisher.published == []


# --------------------------------------------------------------------------
# Revised-spec acceptance integrity and scoping (task 4.9)
# --------------------------------------------------------------------------


def test_second_acceptance_capture_with_different_idempotency_key_is_409(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    """Completing the reserved closure item again under a DIFFERENT
    Idempotency-Key reaches the domain and is refused 409 ``ImmutableRecord``
    with exactly one acceptance row and no second event."""
    dsql.seed("project_customer_project", [_project_row(PROJECT_ID)])
    dsql.seed(
        "project_checklist",
        [_checklist_row(CLOSURE_CHECKLIST_ID, PROJECT_ID, "closure")],
    )
    dsql.seed(
        "project_checklist_item",
        [_acceptance_item_row(ACCEPTANCE_ITEM_ID, CLOSURE_CHECKLIST_ID)],
    )
    as_caller(PM)
    first = _invoke(
        complete_project_checklist_item_handler,
        "POST",
        f"{BASE_PATH}/projectChecklistItem/{ACCEPTANCE_ITEM_ID}/complete",
        body={"evidenceReference": "ev-1"},
        key="key-accept-1",
    )
    assert first["statusCode"] == 200
    assert len(dsql.tables["project_customer_acceptance"]) == 1
    assert len(publisher.published) == 1
    second = _invoke(
        complete_project_checklist_item_handler,
        "POST",
        f"{BASE_PATH}/projectChecklistItem/{ACCEPTANCE_ITEM_ID}/complete",
        body={"evidenceReference": "ev-2"},
        key="key-accept-2",
    )
    assert second["statusCode"] == 409
    assert json.loads(second["body"])["reason"] == "ImmutableRecord"
    assert len(dsql.tables["project_customer_acceptance"]) == 1
    assert dsql.tables["project_customer_acceptance"][0]["evidence_reference"] == "ev-1"
    assert (
        dsql.tables["project_customer_acceptance"][0]["accepted_by_user_id"]
        == "user-pm"
    )
    assert len(publisher.published) == 1  # the rejected capture publishes nothing


def test_only_closure_reserved_acceptance_item_captures_acceptance(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    """A handoff item that happens to carry itemKey customerAcceptance is an
    ordinary item: the closure checklist's reserved item's completion is the
    only creation path."""
    dsql.seed("project_customer_project", [_project_row(PROJECT_ID)])
    dsql.seed(
        "project_checklist",
        [_checklist_row(HANDOFF_CHECKLIST_ID, PROJECT_ID, "handoff")],
    )
    dsql.seed(
        "project_checklist_item",
        [_acceptance_item_row(ACCEPTANCE_ITEM_ID, HANDOFF_CHECKLIST_ID)],
    )
    as_caller(PM)
    resp = _invoke(
        complete_project_checklist_item_handler,
        "POST",
        f"{BASE_PATH}/projectChecklistItem/{ACCEPTANCE_ITEM_ID}/complete",
        body={"evidenceReference": "ev-1"},
        key="key-handoff-acceptance",
    )
    assert resp["statusCode"] == 200
    assert dsql.tables.get("project_customer_acceptance", []) == []


def test_acceptance_evidence_reference_is_stored_verbatim_inert_string(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    """``evidence_reference`` stays an inert string: stored and returned
    verbatim, never fetched."""
    dsql.seed("project_customer_project", [_project_row(PROJECT_ID)])
    dsql.seed(
        "project_checklist",
        [_checklist_row(CLOSURE_CHECKLIST_ID, PROJECT_ID, "closure")],
    )
    dsql.seed(
        "project_checklist_item",
        [_acceptance_item_row(ACCEPTANCE_ITEM_ID, CLOSURE_CHECKLIST_ID)],
    )
    evidence = "https://unreachable.invalid/evidence/ev-1"
    as_caller(PM)
    resp = _invoke(
        complete_project_checklist_item_handler,
        "POST",
        f"{BASE_PATH}/projectChecklistItem/{ACCEPTANCE_ITEM_ID}/complete",
        body={"evidenceReference": evidence},
        key="key-evidence",
    )
    assert resp["statusCode"] == 200
    row = dsql.tables["project_customer_acceptance"][0]
    assert row["evidence_reference"] == evidence
    with use_caller(PM):
        read = get_project_acceptance(
            _request("GET", f"{BASE_PATH}/projectAcceptance/{row['id']}")
        )
    assert read.status == 200
    assert read.body["evidenceReference"] == evidence


def test_acceptance_read_by_non_covering_caller_is_403_no_data(
    dsql: Any, vp: Any
) -> None:
    dsql.seed(
        "identity_customer_assignment",
        [{"user_id": "user-pm2", "customer_key": "c-2"}],
    )
    dsql.seed("project_customer_project", [_project_row(PROJECT_ID)])
    dsql.seed(
        "project_customer_acceptance", [_acceptance_row(ACCEPTANCE_ID, PROJECT_ID)]
    )
    with use_caller(PM2), pytest.raises(TmfApiError) as exc_info:
        get_project_acceptance(
            _request("GET", f"{BASE_PATH}/projectAcceptance/{ACCEPTANCE_ID}")
        )
    assert exc_info.value.kind.value == 403
    assert exc_info.value.reason == "Forbidden"
    assert "ev-1" not in str(exc_info.value)


def test_acceptance_list_filtered_by_non_covering_project_is_403_no_data(
    dsql: Any, vp: Any
) -> None:
    dsql.seed(
        "identity_customer_assignment",
        [{"user_id": "user-pm2", "customer_key": "c-2"}],
    )
    dsql.seed("project_customer_project", [_project_row(PROJECT_ID)])
    dsql.seed(
        "project_customer_acceptance", [_acceptance_row(ACCEPTANCE_ID, PROJECT_ID)]
    )
    with use_caller(PM2), pytest.raises(TmfApiError) as exc_info:
        list_project_acceptance(
            _request(
                "GET",
                f"{BASE_PATH}/projectAcceptance",
                query=f"customerProjectId={PROJECT_ID}",
            )
        )
    assert exc_info.value.kind.value == 403
    assert exc_info.value.reason == "Forbidden"


def test_acceptance_list_row_filters_to_assigned_customers(dsql: Any, vp: Any) -> None:
    dsql.seed(
        "project_customer_project",
        [
            _project_row(PROJECT_ID, customer="c-1"),
            _project_row(OTHER_PROJECT_ID, customer="c-2", owner="user-pm2"),
        ],
    )
    dsql.seed(
        "project_customer_acceptance",
        [
            _acceptance_row(ACCEPTANCE_ID, PROJECT_ID, evidence="ev-1"),
            _acceptance_row(
                OTHER_ACCEPTANCE_ID,
                OTHER_PROJECT_ID,
                accepted_by="user-pm2",
                evidence="ev-2",
            ),
        ],
    )
    with use_caller(PM):
        resp = list_project_acceptance(
            _request("GET", f"{BASE_PATH}/projectAcceptance")
        )
    assert resp.status == 200
    assert [item["customerProjectId"] for item in resp.body] == [PROJECT_ID]
    assert resp.headers["X-Result-Count"] == "1"


def test_acceptance_read_by_covering_caller_is_200_after_closure(
    dsql: Any, vp: Any
) -> None:
    dsql.seed(
        "project_customer_project",
        [_project_row(PROJECT_ID, state="closed")],
    )
    dsql.seed(
        "project_customer_acceptance", [_acceptance_row(ACCEPTANCE_ID, PROJECT_ID)]
    )
    with use_caller(PM):
        resp = get_project_acceptance(
            _request("GET", f"{BASE_PATH}/projectAcceptance/{ACCEPTANCE_ID}")
        )
    assert resp.status == 200
    assert resp.body["acceptedByUserId"] == "user-pm"
    assert resp.body["evidenceReference"] == "ev-1"
    assert resp.body["acceptedAt"] == NOW.isoformat()


def test_acceptance_patch_delete_always_409_immutable_record(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    dsql.seed(
        "project_customer_acceptance", [_acceptance_row(ACCEPTANCE_ID, PROJECT_ID)]
    )
    as_caller(ADMIN)
    patch = _invoke(
        patch_project_acceptance_handler,
        "PATCH",
        f"{BASE_PATH}/projectAcceptance/{ACCEPTANCE_ID}",
        body={"evidenceReference": "tampered"},
        key="key-accept-patch",
    )
    assert patch["statusCode"] == 409
    assert json.loads(patch["body"])["reason"] == "ImmutableRecord"
    delete = _invoke(
        delete_project_acceptance_handler,
        "DELETE",
        f"{BASE_PATH}/projectAcceptance/{ACCEPTANCE_ID}",
        key="key-accept-delete",
    )
    assert delete["statusCode"] == 409
    assert json.loads(delete["body"])["reason"] == "ImmutableRecord"
    assert len(dsql.tables["project_customer_acceptance"]) == 1
    assert dsql.tables["project_customer_acceptance"][0]["evidence_reference"] == "ev-1"


# --------------------------------------------------------------------------
# DEF-PM-02 / DEF-PM-04 — contract query validation and the item key
# --------------------------------------------------------------------------

_NEW_COLLECTION_HANDLERS: dict[str, Any] = {
    f"{BASE_PATH}/projectAssignmentRule": list_project_assignment_rule,
    f"{BASE_PATH}/projectChecklistTemplate": list_project_checklist_template,
    f"{BASE_PATH}/projectChecklist": list_project_checklist,
    f"{BASE_PATH}/projectChecklistItem": list_project_checklist_item,
    f"{BASE_PATH}/projectAcceptance": list_project_acceptance,
    f"{BASE_PATH}/overdueTask": list_overdue_task,
}


@pytest.mark.parametrize(
    "path,query",
    [
        (f"{BASE_PATH}/projectAssignmentRule", "fields=totallyUnknown"),
        (f"{BASE_PATH}/projectAssignmentRule", "active=not-a-bool"),
        (f"{BASE_PATH}/projectAssignmentRule", "customerExternalId="),
        (f"{BASE_PATH}/projectChecklistTemplate", "fields=totallyUnknown"),
        (f"{BASE_PATH}/projectChecklistTemplate", "kind=not-a-kind"),
        (f"{BASE_PATH}/projectChecklistTemplate", "active=not-a-bool"),
        (f"{BASE_PATH}/projectChecklist", "fields=totallyUnknown"),
        (f"{BASE_PATH}/projectChecklist", "customerProjectId="),
        (f"{BASE_PATH}/projectChecklist", "kind=not-a-kind"),
        (f"{BASE_PATH}/projectChecklistItem", "fields=totallyUnknown"),
        (f"{BASE_PATH}/projectChecklistItem", "projectChecklistId="),
        (f"{BASE_PATH}/projectChecklistItem", "state=not-a-state"),
        (f"{BASE_PATH}/projectAcceptance", "fields=totallyUnknown"),
        (f"{BASE_PATH}/projectAcceptance", "customerProjectId="),
        (f"{BASE_PATH}/overdueTask", "fields=totallyUnknown"),
        (f"{BASE_PATH}/overdueTask", "customerProjectId="),
    ],
)
def test_new_collections_validate_contract_query_parameters(
    path: str, query: str, dsql: Any, vp: Any
) -> None:
    """DEF-PM-02 (ST201): every new collection validates its contract-declared
    query parameters — an unknown ``fields=`` attribute, an empty minLength-1
    filter or an out-of-enum value is a TMF 400 InvalidInput (never silently
    treated as absent)."""
    handler = _NEW_COLLECTION_HANDLERS[path]
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        handler(_request("GET", path, query=query))
    assert exc_info.value.kind.value == 400
    assert exc_info.value.reason == "InvalidInput"


def test_checklist_item_resource_exposes_item_key(dsql: Any, vp: Any) -> None:
    """DEF-PM-04 (contract › ProjectChecklistItem.itemKey): the item resource
    carries the reserved semantic key copied from the template item (the portal
    identifies the customerAcceptance item by it); an ordinary item carries
    itemKey null."""
    ordinary_item_id = "c3d4e5f6-0000-4000-8000-000000000012"
    dsql.seed("project_customer_project", [_project_row(PROJECT_ID)])
    dsql.seed(
        "project_checklist",
        [_checklist_row(CLOSURE_CHECKLIST_ID, PROJECT_ID, "closure")],
    )
    dsql.seed(
        "project_checklist_item",
        [
            _acceptance_item_row(ACCEPTANCE_ITEM_ID, CLOSURE_CHECKLIST_ID),
            {
                **_acceptance_item_row(
                    ordinary_item_id, CLOSURE_CHECKLIST_ID, item_key=None
                ),
                "label": "Supplier invoice clearance",
            },
        ],
    )
    with use_caller(ADMIN):
        reserved = get_project_checklist_item(
            _request("GET", f"{BASE_PATH}/projectChecklistItem/{ACCEPTANCE_ITEM_ID}")
        )
        ordinary = get_project_checklist_item(
            _request("GET", f"{BASE_PATH}/projectChecklistItem/{ordinary_item_id}")
        )
    assert reserved.status == 200
    assert reserved.body.get("itemKey") == "customerAcceptance"
    assert ordinary.status == 200
    assert ordinary.body["itemKey"] is None


def test_checklist_item_read_with_missing_parent_checklist_is_404(
    dsql: Any, vp: Any
) -> None:
    """SEC-02 / CR-7: a checklist item whose parent checklist row is absent is
    refused 404 before any return — never returned fail-open with the
    collection read permit."""
    dangling_checklist_id = "a6b7c8d9-0000-4000-8000-0000000000ff"
    dsql.seed(
        "project_checklist_item",
        [
            _acceptance_item_row(
                ACCEPTANCE_ITEM_ID, dangling_checklist_id, item_key=None
            )
        ],
    )
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        get_project_checklist_item(
            _request("GET", f"{BASE_PATH}/projectChecklistItem/{ACCEPTANCE_ITEM_ID}")
        )
    assert exc_info.value.kind.value == 404
    assert exc_info.value.reason == "NotFound"


# --------------------------------------------------------------------------
# SEC-01 / CR-2 — checklist collections are PM-customer-scoped
# --------------------------------------------------------------------------


class _AllowReadPolicy:
    """Unit policy stand-in allowing every read decision — these tests prove the
    handler's customer row-filter on the checklist collections; the real-Cedar
    permits are verified by the security suite."""

    def is_authorized(self, **kwargs: Any) -> IsAuthorizedResult:
        return IsAuthorizedResult(decision="ALLOW")


def _seed_two_customer_checklists(dsql: Any) -> None:
    dsql.seed(
        "project_customer_project",
        [
            _project_row(PROJECT_ID, customer="c-1"),
            _project_row(OTHER_PROJECT_ID, customer="c-2", owner="user-pm2"),
        ],
    )
    dsql.seed(
        "project_checklist",
        [
            _checklist_row(CLOSURE_CHECKLIST_ID, PROJECT_ID, "closure"),
            _checklist_row(OTHER_CHECKLIST_ID, OTHER_PROJECT_ID, "handoff"),
        ],
    )
    dsql.seed(
        "project_checklist_item",
        [
            _acceptance_item_row(ACCEPTANCE_ITEM_ID, CLOSURE_CHECKLIST_ID),
            {
                **_acceptance_item_row(
                    OTHER_ITEM_ID, OTHER_CHECKLIST_ID, item_key=None
                ),
                "label": "Globex secret label",
            },
        ],
    )


def test_checklist_collection_row_filters_to_assigned_customers(
    dsql: Any, vp: Any
) -> None:
    """SEC-01 / CR-2: ``GET /projectChecklist`` unfiltered returns only the
    PM's assigned customers' checklists; filtering by an unassigned customer's
    project is refused 403 (no data)."""
    _seed_two_customer_checklists(dsql)
    with use_caller(PM):
        resp = list_project_checklist(_request("GET", f"{BASE_PATH}/projectChecklist"))
    assert resp.status == 200
    assert [item["customerProjectId"] for item in resp.body] == [PROJECT_ID]
    assert resp.headers["X-Result-Count"] == "1"
    with use_caller(PM), pytest.raises(TmfApiError) as exc_info:
        list_project_checklist(
            _request(
                "GET",
                f"{BASE_PATH}/projectChecklist",
                query=f"customerProjectId={OTHER_PROJECT_ID}",
            )
        )
    assert exc_info.value.kind.value == 403
    with use_caller(ADMIN):
        admin = list_project_checklist(_request("GET", f"{BASE_PATH}/projectChecklist"))
        filtered = list_project_checklist(
            _request(
                "GET",
                f"{BASE_PATH}/projectChecklist",
                query=f"customerProjectId={OTHER_PROJECT_ID}",
            )
        )
    assert {item["customerProjectId"] for item in admin.body} == {
        PROJECT_ID,
        OTHER_PROJECT_ID,
    }
    assert [item["customerProjectId"] for item in filtered.body] == [OTHER_PROJECT_ID]


def test_checklist_item_collection_row_filters_to_assigned_customers(
    dsql: Any, vp: Any
) -> None:
    """SEC-01 / CR-2: ``GET /projectChecklistItem`` unfiltered returns only the
    items on the PM's assigned projects; filtering by an unassigned checklist is
    refused 403 (no cross-customer label/state leakage)."""
    _seed_two_customer_checklists(dsql)
    with use_caller(PM):
        resp = list_project_checklist_item(
            _request("GET", f"{BASE_PATH}/projectChecklistItem")
        )
    assert resp.status == 200
    assert [item["id"] for item in resp.body] == [ACCEPTANCE_ITEM_ID]
    assert "Globex secret label" not in json.dumps(resp.body)
    with use_caller(PM), pytest.raises(TmfApiError) as exc_info:
        list_project_checklist_item(
            _request(
                "GET",
                f"{BASE_PATH}/projectChecklistItem",
                query=f"projectChecklistId={OTHER_CHECKLIST_ID}",
            )
        )
    assert exc_info.value.kind.value == 403
    with use_caller(ADMIN):
        admin = list_project_checklist_item(
            _request("GET", f"{BASE_PATH}/projectChecklistItem")
        )
        filtered = list_project_checklist_item(
            _request(
                "GET",
                f"{BASE_PATH}/projectChecklistItem",
                query=f"projectChecklistId={OTHER_CHECKLIST_ID}",
            )
        )
    assert {item["id"] for item in admin.body} == {
        ACCEPTANCE_ITEM_ID,
        OTHER_ITEM_ID,
    }
    assert [item["id"] for item in filtered.body] == [OTHER_ITEM_ID]
    assert filtered.body[0]["label"] == "Globex secret label"


def test_pgm_checklist_collections_read_the_supervised_union(dsql: Any) -> None:
    """CR-2 PGM case: a program manager reads the checklist and item collections
    of its supervised PMs' customers only (the shared sub-resource row-filter
    resolves the union)."""
    deps.set_vp_client(_AllowReadPolicy())
    _seed_two_customer_checklists(dsql)
    dsql.seed(
        "identity_customer_assignment",
        [{"user_id": "user-pm2", "customer_key": "c-2"}],
    )
    dsql.seed(
        "identity_program_assignment",
        [
            {
                "id": "pa-1",
                "program_manager_user_id": PGM.subject,
                "project_manager_user_id": "user-pm2",
                "assigned_at": NOW,
            }
        ],
    )
    with use_caller(PGM):
        checklists = list_project_checklist(
            _request("GET", f"{BASE_PATH}/projectChecklist")
        )
        items = list_project_checklist_item(
            _request("GET", f"{BASE_PATH}/projectChecklistItem")
        )
    assert [c["customerProjectId"] for c in checklists.body] == [OTHER_PROJECT_ID]
    assert [i["id"] for i in items.body] == [OTHER_ITEM_ID]
    with use_caller(PGM), pytest.raises(TmfApiError) as exc_info:
        list_project_checklist(
            _request(
                "GET",
                f"{BASE_PATH}/projectChecklist",
                query=f"customerProjectId={PROJECT_ID}",
            )
        )
    assert exc_info.value.kind.value == 403
