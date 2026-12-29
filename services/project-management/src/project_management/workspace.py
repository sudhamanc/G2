"""PM-workspace handlers (add-pm-assignment-and-checklists, task 6.5; design
D4/D8/D9). The task-action commands (recall / bypass / transfer) and the two
computed reads (overdue tasks, my follow-ups), both caller-scoped per the
role matrix.

The task actions follow the common command envelope: load the task (404) →
load its project → authorize ``manageProjectAssignment`` on the project record
(owner / supervising PGM / admin) → the uniform closed-project guard (409
``ProjectClosed``) → one DSQL transaction (the domain service writes the
append-only action row + the event) → reply + publish-after-commit. The bypass
reason is mandatory (400 ``BypassReasonRequired`` before the transaction); the
transfer target must be an active user (400 ``InvalidTarget``).

The overdue read is derived at query time and scoped to the caller's role (PM
→ owned, PGM → supervised union, admin / internal-read-only → all). The
follow-ups read is caller-scoped and role-free (``MyFollowUps``, m-3426 — every
signed-in user reads only their own aggregate) and unpaged (documented
deviation — per-user cardinality is small).
"""

from __future__ import annotations

from typing import Any

from galaxy_common import (
    IdempotencySpec,
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.auth import current_caller
from galaxy_common.directory import is_active_user
from galaxy_common.policy import authorize
from pydantic import BaseModel, ConfigDict, ValidationError

from project_management import deps, domain, events, repository
from project_management.config import BASE_PATH, auth_config
from project_management.domain import assignment as assignment_domain
from project_management.domain import workspace as workspace_domain
from project_management.reads import (
    apply_fields,
    page_headers,
    parse_fields,
    parse_filter,
    parse_paging,
    path_id,
    uuid_or_404,
)

__all__ = [
    "bypass_project_task_handler",
    "list_my_follow_ups_handler",
    "list_overdue_task_handler",
    "recall_project_task_handler",
    "transfer_project_task_handler",
]

_ASSIGNMENT_ACTION = "manageProjectAssignment"
_PROJECT_RECORD = "ProjectRecord"


# --------------------------------------------------------------------------
# Boundary models (closed)
# --------------------------------------------------------------------------


class ProjectTaskBypassCommand(BaseModel):
    """The bypass body (contract › ProjectTaskBypassCommand — closed against
    ``{reason}``, mandatory)."""

    model_config = ConfigDict(extra="forbid")

    reason: str


class ProjectTaskTransferCommand(BaseModel):
    """The transfer body (contract › ProjectTaskTransferCommand — closed
    against ``{targetOwner}``)."""

    model_config = ConfigDict(extra="forbid")

    targetOwner: str


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _actor() -> str:
    caller = current_caller()
    if caller is None:
        raise TmfApiError(
            TmfErrorKind.AUTHENTICATION,
            reason="MissingToken",
            message="An authenticated principal is required",
        )
    return caller.subject


def _caller_roles() -> tuple[str, ...]:
    caller = current_caller()
    return caller.roles if caller is not None else ()


def _validation_error(exc: ValidationError) -> TmfApiError:
    errors = exc.errors()
    first: Any = errors[0] if errors else {}
    location = ".".join(str(part) for part in first.get("loc", ()))
    return domain.invalid_input(
        f"{location or 'body'}: {first.get('msg', 'invalid request')}"
    )


def _task_resource(row: dict[str, Any]) -> dict[str, Any]:
    return events.task_to_resource(row, BASE_PATH)


def _load_task_project(task_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load the task (404) and its project (404) — the authorization + the
    closed guard key off the project."""

    def work(conn: Any) -> tuple[dict[str, Any], dict[str, Any]] | None:
        task = repository.get_task_by_id(conn, task_id)
        if task is None:
            return None
        project = repository.get_project_by_id(conn, str(task["customer_project_id"]))
        if project is None:  # pragma: no cover — the task references it
            return None
        return task, project

    result = db.transaction(work, provider=deps.get_provider())
    if result is None:
        raise domain.not_found("project task", task_id)
    return result


def _authorize_task_action(project: dict[str, Any]) -> None:
    owner = project.get("owner_user_id")
    extra: dict[str, Any] = {}
    if owner is not None:
        extra["targetOwner"] = owner
    authorize(
        action=_ASSIGNMENT_ACTION,
        resource=_PROJECT_RECORD,
        resource_id=str(project["id"]),
        target_customer=str(project["customer_external_id"]),
        extra_context=extra,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


# --------------------------------------------------------------------------
# Task actions (6.5)
# --------------------------------------------------------------------------


def recall_project_task(request: TmfRequest) -> TmfResponse:
    """``POST /projectTask/{id}/recall`` — open/inProgress → open + owner null;
    a final state is 409 ``TaskFinalState``."""
    task_id = str(uuid_or_404(path_id(request, "projectTask")))
    _task, project = _load_task_project(task_id)
    _authorize_task_action(project)
    assignment_domain.ensure_project_open(project)
    updated, outbox = workspace_domain.recall_task(
        deps.get_provider(), task_id=task_id, actor=_actor()
    )
    events.publish_rows(outbox, provider=deps.get_provider())
    return TmfResponse(200, _task_resource(updated))


def bypass_project_task(request: TmfRequest) -> TmfResponse:
    """``POST /projectTask/{id}/bypass`` — the reason is mandatory (400
    ``BypassReasonRequired`` before the transaction); → ``bypassed``, excluded
    from open/overdue counts."""
    task_id = str(uuid_or_404(path_id(request, "projectTask")))
    if request.json is None:
        raise domain.invalid_input("a projectTask bypass body is required")
    try:
        body = ProjectTaskBypassCommand.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    if not body.reason.strip():
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="BypassReasonRequired",
            message="A bypass requires a non-empty reason",
        )
    _task, project = _load_task_project(task_id)
    _authorize_task_action(project)
    assignment_domain.ensure_project_open(project)
    updated, outbox = workspace_domain.bypass_task(
        deps.get_provider(), task_id=task_id, actor=_actor(), reason=body.reason
    )
    events.publish_rows(outbox, provider=deps.get_provider())
    return TmfResponse(200, _task_resource(updated))


def transfer_project_task(request: TmfRequest) -> TmfResponse:
    """``POST /projectTask/{id}/transfer`` — the target must be an **active
    user** (400 ``InvalidTarget`` otherwise)."""
    task_id = str(uuid_or_404(path_id(request, "projectTask")))
    if request.json is None:
        raise domain.invalid_input("a projectTask transfer body is required")
    try:
        body = ProjectTaskTransferCommand.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    if not body.targetOwner.strip():
        raise domain.invalid_input("targetOwner must not be empty")
    # The target must be an active user (the directory helper; 400 otherwise).
    if not is_active_user(body.targetOwner, provider=deps.get_provider()):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidTarget",
            message=f"User '{body.targetOwner}' is not an active user",
        )
    _task, project = _load_task_project(task_id)
    _authorize_task_action(project)
    assignment_domain.ensure_project_open(project)
    updated, outbox = workspace_domain.transfer_task(
        deps.get_provider(),
        task_id=task_id,
        target_owner=body.targetOwner,
        actor=_actor(),
    )
    events.publish_rows(outbox, provider=deps.get_provider())
    return TmfResponse(200, _task_resource(updated))


# --------------------------------------------------------------------------
# Computed reads (6.5)
# --------------------------------------------------------------------------


def _overdue_resource(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": entry["id"],
        "href": f"{BASE_PATH}/projectTask/{entry['id']}",
        "@type": "OverdueTask",
        "title": entry["title"],
        "status": entry["status"],
        "owner": entry.get("owner"),
        "customerProjectId": entry["customerProjectId"],
        "customerExternalId": entry.get("customerExternalId"),
        "dueDate": domain.iso(entry.get("dueDate")),
        "daysPastDue": entry["daysPastDue"],
    }


def list_overdue_task(request: TmfRequest) -> TmfResponse:
    """``GET /overdueTask`` — derived at query time, scoped to the caller's
    role (PM → owned, PGM → supervised, admin / internal-read-only → all).
    Validates the contract query parameters (``fields=`` allow-list; the
    non-empty ``customerProjectId`` filter)."""
    offset, limit = parse_paging(request)
    fields = parse_fields(request, domain.OVERDUE_TASK_FIELDS)
    customer_project_id = parse_filter(request, "customerProjectId")
    authorize(
        action="readProjectData",
        resource="ProjectCollection",
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    total, entries = workspace_domain.list_overdue_tasks(
        deps.get_provider(),
        caller_sub=_actor(),
        roles=_caller_roles(),
        customer_project_id=customer_project_id,
        offset=offset,
        limit=limit,
    )
    items = apply_fields(
        [_overdue_resource(entry) for entry in entries],
        fields,
        domain.OVERDUE_TASK_REQUIRED,
    )
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


def _followup_project_resource(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": entry["id"],
        "name": entry["name"],
        "customerExternalId": entry["customerExternalId"],
        "state": entry["state"],
        "executionReadiness": entry.get("executionReadiness", "pending"),
    }


def _followup_task_resource(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": entry["id"],
        "title": entry["title"],
        "customerProjectId": entry["customerProjectId"],
        "status": entry["status"],
        "dueDate": domain.iso(entry.get("dueDate")),
        "overdue": entry.get("overdue", False),
    }


def list_my_follow_ups(request: TmfRequest) -> TmfResponse:
    """``GET /myFollowUps`` — the caller's aggregate (owned projects / open
    tasks incl. ad hoc; no checklist items — D-FOLLOWUPS-CHECKLISTS / m-2970),
    scoped to the caller; unpaged (documented deviation).

    Authorizes ``readProjectData`` on the role-free ``MyFollowUps`` resource
    type (m-3426): every signed-in user may read their own aggregate (no role
    or customer condition in the permit); the query is pinned to
    ``caller.subject``, so the response carries only the caller's own entries.
    """
    authorize(
        action="readProjectData",
        resource="MyFollowUps",
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    aggregate = workspace_domain.get_my_follow_ups(
        deps.get_provider(), caller_sub=_actor()
    )
    body = {
        "projects": [_followup_project_resource(p) for p in aggregate["projects"]],
        "tasks": [_followup_task_resource(t) for t in aggregate["tasks"]],
    }
    return TmfResponse(200, body)


# --------------------------------------------------------------------------
# tmf_handler wiring
# --------------------------------------------------------------------------

recall_project_task_handler = tmf_handler(
    recall_project_task,
    idempotency=IdempotencySpec(required=True),
    handler_name="projectTask.recall",
    auth=auth_config(),
)
bypass_project_task_handler = tmf_handler(
    bypass_project_task,
    idempotency=IdempotencySpec(required=True),
    handler_name="projectTask.bypass",
    auth=auth_config(),
)
transfer_project_task_handler = tmf_handler(
    transfer_project_task,
    idempotency=IdempotencySpec(required=True),
    handler_name="projectTask.transfer",
    auth=auth_config(),
)
list_overdue_task_handler = tmf_handler(
    list_overdue_task, handler_name="overdueTask.list", auth=auth_config()
)
list_my_follow_ups_handler = tmf_handler(
    list_my_follow_ups, handler_name="myFollowUps.list", auth=auth_config()
)
