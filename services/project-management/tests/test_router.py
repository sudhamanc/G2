"""Unit tests for the router dispatch (task 4.1): every one of the 25 routes
dispatches to its per-route handler, unknown routes answer a TMF-shaped 404,
and the 401/403/501 keep the TMF Error body with no data disclosed."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from conftest import ADMIN, PM, UNASSIGNED_CUSTOMER
from galaxy_common.testing import make_api_event

from project_management import (
    appointments,
    assignment,
    documents,
    notes,
    overrides,
    reads,
    reports,
    router,
    workspace,
    writes,
)
from project_management.config import BASE_PATH

#: The 25 contracted operations: (method, path, handler attribute).
ROUTES: list[tuple[str, str, Any]] = [
    ("GET", f"{BASE_PATH}/customerProject", reads.list_customer_project_handler),
    ("POST", f"{BASE_PATH}/customerProject", writes.create_customer_project_handler),
    ("GET", f"{BASE_PATH}/customerProject/{{id}}", reads.get_customer_project_handler),
    (
        "PATCH",
        f"{BASE_PATH}/customerProject/{{id}}",
        writes.patch_customer_project_handler,
    ),
    (
        "GET",
        f"{BASE_PATH}/customerProject/{{id}}/jeopardySummary",
        reads.get_jeopardy_summary_handler,
    ),
    ("GET", f"{BASE_PATH}/projectSite", reads.list_project_site_handler),
    ("GET", f"{BASE_PATH}/projectSite/{{id}}", reads.get_project_site_handler),
    ("GET", f"{BASE_PATH}/milestone", reads.list_milestone_handler),
    ("GET", f"{BASE_PATH}/milestone/{{id}}", reads.get_milestone_handler),
    ("GET", f"{BASE_PATH}/raItem", reads.list_ra_item_handler),
    ("POST", f"{BASE_PATH}/raItem", writes.create_ra_item_handler),
    ("GET", f"{BASE_PATH}/raItem/{{id}}", reads.get_ra_item_handler),
    ("PATCH", f"{BASE_PATH}/raItem/{{id}}", writes.patch_ra_item_handler),
    ("GET", f"{BASE_PATH}/projectTask", reads.list_project_task_handler),
    ("POST", f"{BASE_PATH}/projectTask", writes.create_project_task_handler),
    ("GET", f"{BASE_PATH}/projectTask/{{id}}", reads.get_project_task_handler),
    ("PATCH", f"{BASE_PATH}/projectTask/{{id}}", writes.patch_project_task_handler),
    ("GET", f"{BASE_PATH}/appointment", reads.list_appointment_handler),
    ("POST", f"{BASE_PATH}/appointment", appointments.create_appointment_handler),
    ("GET", f"{BASE_PATH}/appointment/{{id}}", reads.get_appointment_handler),
    (
        "PATCH",
        f"{BASE_PATH}/appointment/{{id}}",
        appointments.patch_appointment_handler,
    ),
    ("GET", f"{BASE_PATH}/statusReport", reads.list_status_report_handler),
    ("POST", f"{BASE_PATH}/statusReport", reports.generate_status_report_handler),
    ("GET", f"{BASE_PATH}/statusReport/{{id}}", reads.get_status_report_handler),
    (
        "POST",
        f"{BASE_PATH}/statusReport/{{id}}/export",
        reports.export_status_report_handler,
    ),
]

_OWNERS = (reads, writes, appointments, reports)


def test_exactly_twenty_five_contracted_operations() -> None:
    """The 25 contracted operations (#6's sixteen + the nine
    add-project-reporting-and-appointments operations)."""
    assert len(ROUTES) == 25
    resources = {
        path.split("/v5/")[-1].split("/")[0].split("{")[0] for _, path, _ in ROUTES
    }
    assert resources == {
        "customerProject",
        "projectSite",
        "milestone",
        "raItem",
        "projectTask",
        "appointment",
        "statusReport",
    }
    methods = {method for method, _, _ in ROUTES}
    # The 25 core routes carry no PUT/DELETE; the four forecast-override
    # routes below add them (add-four-date-model, contract 1.5.0).
    assert methods == {"GET", "POST", "PATCH"}


@pytest.mark.parametrize(("method", "path_template", "handler"), ROUTES)
def test_every_route_dispatches(
    method: str, path_template: str, handler: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each route dispatches to its per-route handler (the dispatch is
    proven by replacing the handler with a sentinel — the router reads the
    handler off the owning module at dispatch time)."""
    sentinel = {"statusCode": 418, "body": "{}", "headers": {}}
    called: list[Any] = []

    def fake_handler(event: Any, context: Any) -> dict[str, Any]:
        called.append((event, context))
        return sentinel

    module = next(mod for mod in _OWNERS if handler in vars(mod).values())
    attr = next(name for name, value in vars(module).items() if value is handler)
    monkeypatch.setattr(module, attr, fake_handler)

    path = path_template.replace("{id}", str(uuid.uuid4()))
    event = make_api_event(method=method, path=path)
    response = router.handler(event, None)
    assert response is sentinel
    assert called


def test_unknown_route_is_tmf_404() -> None:
    response = router.handler(
        make_api_event(method="GET", path=f"{BASE_PATH}/bogus"), None
    )
    assert response["statusCode"] == 404
    body = json.loads(response["body"])
    assert body["code"] == "404"
    assert body["reason"] == "NotFound"
    assert response["headers"]["content-type"] == "application/json"
    assert "x-correlation-id" in response["headers"]


def test_unknown_method_on_a_known_route_is_tmf_404() -> None:
    response = router.handler(
        make_api_event(method="DELETE", path=f"{BASE_PATH}/customerProject"), None
    )
    assert response["statusCode"] == 404


def test_wrong_base_path_is_tmf_404() -> None:
    response = router.handler(
        make_api_event(method="GET", path="/tmf-api/somethingElse/v5/customerProject"),
        None,
    )
    assert response["statusCode"] == 404


def test_unauthenticated_request_is_refused_tmf_shape_no_data(
    as_caller: Any, monkeypatch: pytest.MonkeyPatch, dsql: Any
) -> None:
    """401 keeps the TMF Error body; no project data is disclosed."""
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    def fake_authenticate(event: Any, config: Any) -> None:
        raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken")

    monkeypatch.setattr("galaxy_common.handler.authenticate", fake_authenticate)
    response = router.handler(
        make_api_event(method="GET", path=f"{BASE_PATH}/customerProject"), None
    )
    assert response["statusCode"] == 401
    body = json.loads(response["body"])
    assert body["code"] == "401"
    assert body["reason"] == "MissingToken"


def test_authorized_request_reaches_the_handler(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """A known route authenticates (the verified caller) and reaches its
    handler."""
    as_caller(ADMIN)
    response = router.handler(
        make_api_event(method="GET", path=f"{BASE_PATH}/customerProject"), None
    )
    assert response["statusCode"] == 200


def test_unassigned_customer_item_is_403_no_data(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """R2: a request for another customer's appointment through the router
    is a 403 with **no item data** (the per-item Cedar decision)."""
    from datetime import UTC, datetime

    from galaxy_common import db

    from project_management import deps, repository

    appointment_id = str(uuid.uuid4())

    def work(conn: Any) -> None:
        repository.insert_manual_project(
            conn,
            project_id=str(uuid.uuid4()),
            customer_external_id=UNASSIGNED_CUSTOMER,
            name="Other",
            description=None,
        )
        project = conn.tables["project_customer_project"][-1]
        repository.insert_appointment(
            conn,
            appointment_id=appointment_id,
            project_id=str(project["id"]),
            site_id=None,
            category=None,
            description=None,
            valid_for_start=datetime(2027, 2, 10, 9, tzinfo=UTC),
            valid_for_end=datetime(2027, 2, 10, 11, tzinfo=UTC),
            related_party=[],
            related_place={},
            related_entity=[],
            transitions=[],
            created_by="user-pm",
        )

    db.transaction(work, provider=deps.get_provider())
    as_caller(PM)
    response = router.handler(
        make_api_event(method="GET", path=f"{BASE_PATH}/appointment/{appointment_id}"),
        None,
    )
    assert response["statusCode"] == 403
    assert appointment_id not in response["body"]


def test_policy_unavailable_is_503_fail_closed(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    """R2/R9: VP unavailable → 503 PolicyServiceUnavailable (fail closed)."""
    from conftest import FakePolicyClient

    from project_management import deps

    deps.set_vp_client(FakePolicyClient(raises=RuntimeError("vp down")))
    as_caller(PM)
    response = router.handler(
        make_api_event(method="GET", path=f"{BASE_PATH}/appointment"), None
    )
    assert response["statusCode"] == 503
    body = json.loads(response["body"])
    assert body["reason"] == "PolicyServiceUnavailable"


# --------------------------------------------------------------------------
# add-project-documents-and-notes — the document/note/requirement routes
# --------------------------------------------------------------------------

#: The 17 document/note operations (method, path template, handler).
DOCUMENT_NOTE_ROUTES: list[tuple[str, str, Any]] = [
    ("GET", f"{BASE_PATH}/document", documents.list_document_handler),
    ("POST", f"{BASE_PATH}/document", documents.create_document_handler),
    (
        "POST",
        f"{BASE_PATH}/document/uploadIntent",
        documents.create_document_upload_intent_handler,
    ),
    ("GET", f"{BASE_PATH}/document/{{id}}", documents.get_document_handler),
    (
        "GET",
        f"{BASE_PATH}/document/{{id}}/versions",
        documents.list_document_version_handler,
    ),
    (
        "GET",
        f"{BASE_PATH}/document/{{id}}/versions/{{version}}",
        documents.get_document_version_handler,
    ),
    (
        "POST",
        f"{BASE_PATH}/document/{{id}}/content",
        documents.get_document_content_handler,
    ),
    ("GET", f"{BASE_PATH}/documentType", documents.list_document_type_handler),
    (
        "GET",
        f"{BASE_PATH}/documentUploadPolicy",
        documents.get_document_upload_policy_handler,
    ),
    (
        "GET",
        f"{BASE_PATH}/documentRequirement",
        documents.list_document_requirement_handler,
    ),
    (
        "POST",
        f"{BASE_PATH}/documentRequirement",
        documents.create_document_requirement_handler,
    ),
    (
        "DELETE",
        f"{BASE_PATH}/documentRequirement/{{id}}",
        documents.delete_document_requirement_handler,
    ),
    (
        "GET",
        f"{BASE_PATH}/documentRequirementStatus",
        documents.get_document_requirement_status_handler,
    ),
    ("GET", f"{BASE_PATH}/note", notes.list_note_handler),
    ("POST", f"{BASE_PATH}/note", notes.create_note_handler),
    ("GET", f"{BASE_PATH}/note/{{id}}", notes.get_note_handler),
    ("DELETE", f"{BASE_PATH}/note/{{id}}", notes.delete_note_handler),
]

_DOC_OWNERS = (documents, notes)


@pytest.mark.parametrize(("method", "path_template", "handler"), DOCUMENT_NOTE_ROUTES)
def test_every_document_note_route_dispatches(
    method: str, path_template: str, handler: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each document/note route dispatches to its per-route handler (the
    sentinel proves the dispatch; the router reads the handler off the owning
    module at dispatch time)."""
    sentinel = {"statusCode": 418, "body": "{}", "headers": {}}
    called: list[Any] = []

    def fake_handler(event: Any, context: Any) -> dict[str, Any]:
        called.append((event, context))
        return sentinel

    module = next(mod for mod in _DOC_OWNERS if handler in vars(mod).values())
    attr = next(name for name, value in vars(module).items() if value is handler)
    monkeypatch.setattr(module, attr, fake_handler)

    path = path_template.replace("{id}", str(uuid.uuid4())).replace("{version}", "1")
    event = make_api_event(method=method, path=path)
    response = router.handler(event, None)
    assert response is sentinel
    assert called


# --------------------------------------------------------------------------
# add-four-date-model — the forecast override routes (PUT/DELETE)
# --------------------------------------------------------------------------

#: The four add-four-date-model forecast-override operations
#: (contracts/openapi/project-management.yaml 1.5.0).
FORECAST_OVERRIDE_ROUTES: list[tuple[str, str, Any]] = [
    (
        "PUT",
        f"{BASE_PATH}/milestone/{{id}}/forecastOverride",
        overrides.set_milestone_forecast_override_handler,
    ),
    (
        "DELETE",
        f"{BASE_PATH}/milestone/{{id}}/forecastOverride",
        overrides.clear_milestone_forecast_override_handler,
    ),
    (
        "PUT",
        f"{BASE_PATH}/siteService/{{id}}/forecastOverride",
        overrides.set_site_service_forecast_override_handler,
    ),
    (
        "DELETE",
        f"{BASE_PATH}/siteService/{{id}}/forecastOverride",
        overrides.clear_site_service_forecast_override_handler,
    ),
]


@pytest.mark.parametrize(
    ("method", "path_template", "handler"), FORECAST_OVERRIDE_ROUTES
)
def test_every_forecast_override_route_dispatches(
    method: str, path_template: str, handler: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each forecast-override route dispatches to its handler; the router
    reads the handler off ``project_management.overrides`` at dispatch time."""
    sentinel = {"statusCode": 418, "body": "{}", "headers": {}}
    called: list[Any] = []

    def fake_handler(event: Any, context: Any) -> dict[str, Any]:
        called.append((event, context))
        return sentinel

    attr = next(name for name, value in vars(overrides).items() if value is handler)
    monkeypatch.setattr(overrides, attr, fake_handler)

    path = path_template.replace("{id}", str(uuid.uuid4()))
    event = make_api_event(method=method, path=path)
    response = router.handler(event, None)
    assert response is sentinel
    assert called


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", f"{BASE_PATH}/milestone/{{id}}/forecastOverride"),
        ("POST", f"{BASE_PATH}/milestone/{{id}}/forecastOverride"),
        ("PATCH", f"{BASE_PATH}/siteService/{{id}}/forecastOverride"),
        ("GET", f"{BASE_PATH}/siteService/{{id}}"),
    ],
)
def test_methods_without_a_contracted_override_route_are_tmf_404(
    method: str, path: str
) -> None:
    event = make_api_event(method=method, path=path.replace("{id}", str(uuid.uuid4())))
    response = router.handler(event, None)
    assert response["statusCode"] == 404
    body = json.loads(response["body"])
    assert body["code"] == "404"
    assert body["reason"] == "NotFound"


def test_literal_upload_intent_is_not_shadowed_by_document_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The literal ``/document/uploadIntent`` segment is matched BEFORE the
    parameterised ``/document/{id}`` (design › Contracts) — a POST to
    ``uploadIntent`` reaches the intent handler, never ``get_document``."""
    intent_sentinel = {"statusCode": 418, "body": "intent", "headers": {}}
    get_sentinel = {"statusCode": 419, "body": "get", "headers": {}}
    monkeypatch.setattr(
        documents, "create_document_upload_intent_handler", lambda e, c: intent_sentinel
    )
    monkeypatch.setattr(documents, "get_document_handler", lambda e, c: get_sentinel)
    response = router.handler(
        make_api_event(method="POST", path=f"{BASE_PATH}/document/uploadIntent"), None
    )
    assert response is intent_sentinel
    # A GET to a document id still reaches get_document.
    monkeypatch.setattr(
        documents, "create_document_upload_intent_handler", lambda e, c: get_sentinel
    )
    response2 = router.handler(
        make_api_event(method="GET", path=f"{BASE_PATH}/document/{uuid.uuid4()}"), None
    )
    assert response2 is get_sentinel


# --------------------------------------------------------------------------
# assign-projects-through-user-groups — the group queue and assignment-target
# reads (task 4.4; contracts/openapi/project-management.yaml 1.6.0)
# --------------------------------------------------------------------------

#: The two additive read routes (contracts/openapi/project-management.yaml
#: 1.6.0): ``listGroupQueue`` and ``listAssignmentTarget``.
ASSIGNMENT_READ_ROUTES: list[tuple[str, str, Any]] = [
    ("GET", f"{BASE_PATH}/groupQueue", assignment.list_group_queue_handler),
    (
        "GET",
        f"{BASE_PATH}/assignmentTarget",
        assignment.list_assignment_target_handler,
    ),
]

#: The delivered routes the task 4.4 verify names: the ownership queues and the
#: rule CRUD keep dispatching as delivered.
DELIVERED_ASSIGNMENT_ROUTES: list[tuple[str, str, Any]] = [
    ("GET", f"{BASE_PATH}/customerProject", reads.list_customer_project_handler),
    ("GET", f"{BASE_PATH}/unassignedQueue", assignment.list_unassigned_queue_handler),
    ("GET", f"{BASE_PATH}/myFollowUps", workspace.list_my_follow_ups_handler),
    ("GET", f"{BASE_PATH}/overdueTask", workspace.list_overdue_task_handler),
    (
        "GET",
        f"{BASE_PATH}/projectAssignmentRule",
        assignment.list_project_assignment_rule_handler,
    ),
    (
        "POST",
        f"{BASE_PATH}/projectAssignmentRule",
        assignment.create_project_assignment_rule_handler,
    ),
    (
        "GET",
        f"{BASE_PATH}/projectAssignmentRule/{{id}}",
        assignment.get_project_assignment_rule_handler,
    ),
    (
        "PATCH",
        f"{BASE_PATH}/projectAssignmentRule/{{id}}",
        assignment.patch_project_assignment_rule_handler,
    ),
    (
        "DELETE",
        f"{BASE_PATH}/projectAssignmentRule/{{id}}",
        assignment.delete_project_assignment_rule_handler,
    ),
]


@pytest.mark.parametrize(("method", "path_template", "handler"), ASSIGNMENT_READ_ROUTES)
def test_every_assignment_read_route_dispatches(
    method: str, path_template: str, handler: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each new read route dispatches to its assignment handler (the sentinel
    proves the dispatch; the router reads the handler off ``assignment`` at
    dispatch time)."""
    sentinel = {"statusCode": 418, "body": "{}", "headers": {}}
    called: list[Any] = []

    def fake_handler(event: Any, context: Any) -> dict[str, Any]:
        called.append((event, context))
        return sentinel

    attr = next(name for name, value in vars(assignment).items() if value is handler)
    monkeypatch.setattr(assignment, attr, fake_handler)

    path = path_template.replace("{id}", str(uuid.uuid4()))
    event = make_api_event(method=method, path=path)
    response = router.handler(event, None)
    assert response is sentinel
    assert called


@pytest.mark.parametrize(
    ("method", "path_template", "handler"), DELIVERED_ASSIGNMENT_ROUTES
)
def test_delivered_assignment_routes_still_dispatch(
    method: str, path_template: str, handler: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The delivered assignment routes dispatch unchanged (no collision with
    the two additive reads)."""
    sentinel = {"statusCode": 418, "body": "{}", "headers": {}}
    called: list[Any] = []

    def fake_handler(event: Any, context: Any) -> dict[str, Any]:
        called.append((event, context))
        return sentinel

    module = next(
        mod
        for mod in (*_OWNERS, assignment, workspace)
        if handler in vars(mod).values()
    )
    attr = next(name for name, value in vars(module).items() if value is handler)
    monkeypatch.setattr(module, attr, fake_handler)

    path = path_template.replace("{id}", str(uuid.uuid4()))
    event = make_api_event(method=method, path=path)
    response = router.handler(event, None)
    assert response is sentinel
    assert called


@pytest.mark.parametrize("resource", ["groupQueue", "assignmentTarget"])
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_assignment_read_routes_have_no_other_contracted_method(
    method: str, resource: str
) -> None:
    """The contract declares only GET on ``/groupQueue`` and
    ``/assignmentTarget``; any other method is a TMF-shaped 404."""
    response = router.handler(
        make_api_event(method=method, path=f"{BASE_PATH}/{resource}"), None
    )
    assert response["statusCode"] == 404
    body = json.loads(response["body"])
    assert body["code"] == "404"
    assert body["reason"] == "NotFound"


@pytest.mark.parametrize("resource", ["groupQueue", "assignmentTarget"])
def test_assignment_read_routes_have_no_item_path(resource: str) -> None:
    """Neither new route has a parameterised ``{id}`` sibling in the contract
    — no route is added outside the contract's paths."""
    response = router.handler(
        make_api_event(method="GET", path=f"{BASE_PATH}/{resource}/{uuid.uuid4()}"),
        None,
    )
    assert response["statusCode"] == 404


@pytest.mark.parametrize(
    "path", [f"{BASE_PATH}/groupQueue", f"{BASE_PATH}/assignmentTarget"]
)
@pytest.mark.parametrize("reason", ["MissingToken", "InvalidToken"])
def test_assignment_read_routes_refuse_missing_or_invalid_token_401_no_data(
    path: str, reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing or invalid bearer token is a 401 TMF ``Error`` with no data
    disclosed on both new read routes."""
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    def fake_authenticate(event: Any, config: Any) -> None:
        raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason=reason)

    monkeypatch.setattr("galaxy_common.handler.authenticate", fake_authenticate)
    response = router.handler(make_api_event(method="GET", path=path), None)
    assert response["statusCode"] == 401
    body = json.loads(response["body"])
    assert body["code"] == "401"
    assert body["reason"] == reason
    assert body["status"] == "401"
    assert set(body) <= {
        "code",
        "reason",
        "message",
        "status",
        "referenceError",
        "@type",
    }
    assert "id" not in body
    assert "name" not in body
    headers = {key.lower(): value for key, value in response["headers"].items()}
    assert headers["content-type"] == "application/json"
    assert headers["x-correlation-id"]


def test_group_queue_read_reaches_the_handler_through_the_router(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    publisher: Any,
    directory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Through the router, the admin's ``GET /groupQueue`` reaches the real
    handler: an empty page with the TMF630 paging headers, and the contract's
    ``groupId`` UUID filter is validated by the handler (400 InvalidInput)."""
    directory.patch(monkeypatch, "project_management.domain.assignment")
    as_caller(ADMIN)
    response = router.handler(
        make_api_event(method="GET", path=f"{BASE_PATH}/groupQueue"), None
    )
    assert response["statusCode"] == 200
    assert response["headers"]["x-total-count"] == "0"
    assert response["headers"]["x-result-count"] == "0"
    assert json.loads(response["body"]) == []
    bad = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE_PATH}/groupQueue",
            query_string="groupId=not-a-uuid",
        ),
        None,
    )
    assert bad["statusCode"] == 400
    assert json.loads(bad["body"])["reason"] == "InvalidInput"


def test_assignment_target_read_reaches_the_handler_through_the_router(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """Through the router, ``GET /assignmentTarget`` reaches the real handler:
    the one-of-scope rule and the admin-only ``kind=group`` rule are enforced
    by the handler's boundary validation, and an unknown project is 404."""
    as_caller(ADMIN)
    missing_scope = router.handler(
        make_api_event(method="GET", path=f"{BASE_PATH}/assignmentTarget"), None
    )
    assert missing_scope["statusCode"] == 400
    body = json.loads(missing_scope["body"])
    assert body["reason"] == "InvalidInput"
    assert body["message"] == (
        "Exactly one of customerProjectId or projectTaskId is required"
    )
    group_on_task = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE_PATH}/assignmentTarget",
            query_string=f"projectTaskId={uuid.uuid4()}&kind=group",
        ),
        None,
    )
    assert group_on_task["statusCode"] == 400
    assert json.loads(group_on_task["body"])["message"] == (
        "kind=group is only offered for a customer project"
    )
    unknown_project = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE_PATH}/assignmentTarget",
            query_string=f"customerProjectId={uuid.uuid4()}",
        ),
        None,
    )
    assert unknown_project["statusCode"] == 404
    assert json.loads(unknown_project["body"])["reason"] == "NotFound"
