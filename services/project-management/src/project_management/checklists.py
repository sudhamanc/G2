"""Checklist handlers (add-pm-assignment-and-checklists, task 6.4; design ›
Handlers). Template CRUD (+ ``template.*`` same-txn audit, TM-5), the
per-project checklist / item reads, item completion (idempotent; the reserved
``customerAcceptance`` item captures the immutable acceptance in the same
transaction) and the acceptance reads + the always-409 ``patch/delete``
(declared so the immutability scenario is contract-testable).

Authorization: template CRUD is admin + program manager (``manageProjectAssignment``
on the ``ProjectChecklistTemplate`` resource); the checklist/item/acceptance
reads are ``readProjectData`` (PM customer-scoping via each row's project);
item completion is ``manageProjectAssignment`` on the project record (owner /
supervising PGM / admin). A closed project refuses every mutation with 409
``ProjectClosed`` (the uniform guard, after Cedar).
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
from galaxy_common.policy import authorize
from pydantic import BaseModel, ConfigDict, ValidationError

from project_management import deps, domain, events, reads, repository
from project_management.config import BASE_PATH, auth_config
from project_management.domain import assignment as assignment_domain
from project_management.domain import checklists as checklists_domain
from project_management.reads import (
    apply_fields,
    page_headers,
    parse_bool_filter,
    parse_fields,
    parse_filter,
    parse_paging,
    path_id,
    uuid_or_404,
)

__all__ = [
    "complete_project_checklist_item_handler",
    "create_project_checklist_template_handler",
    "delete_project_acceptance_handler",
    "delete_project_checklist_template_handler",
    "get_project_acceptance_handler",
    "get_project_checklist_handler",
    "get_project_checklist_item_handler",
    "get_project_checklist_template_handler",
    "list_project_acceptance_handler",
    "list_project_checklist_handler",
    "list_project_checklist_item_handler",
    "list_project_checklist_template_handler",
    "patch_project_acceptance_handler",
    "patch_project_checklist_template_handler",
]

_ASSIGNMENT_ACTION = "manageProjectAssignment"
_TEMPLATE_RESOURCE = "ProjectChecklistTemplate"
_PROJECT_RECORD = "ProjectRecord"

#: The contract checklist-item state enum (ChecklistItemStateFilter).
_CHECKLIST_ITEM_STATES = ("open", "complete")


# --------------------------------------------------------------------------
# Boundary models (closed)
# --------------------------------------------------------------------------


class ChecklistTemplateItemCreate(BaseModel):
    """A template item on create (contract › ProjectChecklistTemplateItemCreate)."""

    model_config = ConfigDict(extra="forbid")

    label: str
    mandatory: bool = False
    itemKey: str | None = None
    defaultOwnerUserId: str | None = None


class ProjectChecklistTemplateCreate(BaseModel):
    """The template create body (contract › ProjectChecklistTemplateCreate)."""

    model_config = ConfigDict(extra="forbid")

    kind: str
    name: str
    priority: int = 0
    active: bool = True
    items: list[ChecklistTemplateItemCreate] = []


class ProjectChecklistTemplatePatch(BaseModel):
    """The template patch body (the patchable set ``name``/``active``; items
    are immutable)."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    active: bool | None = None


class ProjectChecklistItemCompleteCommand(BaseModel):
    """The completion body (contract › ProjectChecklistItemCompleteCommand —
    optional, closed against ``{evidenceReference}``)."""

    model_config = ConfigDict(extra="forbid")

    evidenceReference: str | None = None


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


def _validation_error(exc: ValidationError) -> TmfApiError:
    errors = exc.errors()
    first: Any = errors[0] if errors else {}
    location = ".".join(str(part) for part in first.get("loc", ()))
    return domain.invalid_input(
        f"{location or 'body'}: {first.get('msg', 'invalid request')}"
    )


def _enum_filter(
    request: TmfRequest, name: str, allowed: tuple[str, ...]
) -> str | None:
    """An enum query filter, validated against the contract enum (an invalid
    or empty value is a schema violation → 400 InvalidInput)."""
    value = parse_filter(request, name)
    if value is not None and value not in allowed:
        raise domain.invalid_input(f"{name} must be one of {', '.join(allowed)}")
    return value


def _template_resource(row: dict[str, Any]) -> dict[str, Any]:
    resource_id = str(row["id"])
    return {
        "id": resource_id,
        "href": f"{BASE_PATH}/projectChecklistTemplate/{resource_id}",
        "@type": "ProjectChecklistTemplate",
        "kind": row["kind"],
        "name": row["name"],
        "active": row["active"],
        "items": [
            {
                "id": str(item["id"]),
                "label": item["label"],
                "mandatory": item["mandatory"],
            }
            for item in row.get("items", [])
        ],
    }


def _checklist_resource(row: dict[str, Any]) -> dict[str, Any]:
    resource_id = str(row["id"])
    return {
        "id": resource_id,
        "href": f"{BASE_PATH}/projectChecklist/{resource_id}",
        "@type": "ProjectChecklist",
        "customerProjectId": str(row["customer_project_id"]),
        "kind": row["kind"],
        "templateId": str(row["template_id"]) if row.get("template_id") else None,
        "createdDate": domain.iso(row.get("created_at")),
    }


def _checklist_item_resource(row: dict[str, Any]) -> dict[str, Any]:
    resource_id = str(row["id"])
    resource: dict[str, Any] = {
        "id": resource_id,
        "href": f"{BASE_PATH}/projectChecklistItem/{resource_id}",
        "@type": "ProjectChecklistItem",
        "projectChecklistId": str(row["project_checklist_id"]),
        # The reserved semantic key copied from the template item (contract ›
        # ProjectChecklistItem.itemKey, nullable and meaningful: null marks an
        # ordinary item, ``customerAcceptance`` the acceptance-capturing item).
        "itemKey": row.get("item_key"),
        "label": row["label"],
        "mandatory": row["mandatory"],
        "state": row["state"],
    }
    if row.get("completed_by_user_id"):
        resource["completedByUserId"] = row["completed_by_user_id"]
    if row.get("completed_at") is not None:
        resource["completedAt"] = domain.iso(row.get("completed_at"))
    return resource


def _acceptance_resource(row: dict[str, Any]) -> dict[str, Any]:
    resource_id = str(row["id"])
    return {
        "id": resource_id,
        "href": f"{BASE_PATH}/projectAcceptance/{resource_id}",
        "@type": "ProjectAcceptance",
        "customerProjectId": str(row["customer_project_id"]),
        "acceptedByUserId": row["accepted_by_user_id"],
        "acceptedAt": domain.iso(row.get("accepted_at")),
        "evidenceReference": row.get("evidence_reference"),
    }


def _authorize_template() -> None:
    authorize(
        action=_ASSIGNMENT_ACTION,
        resource=_TEMPLATE_RESOURCE,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _project_customer(project_id: str) -> str | None:
    def work(conn: Any) -> str | None:
        project = repository.get_project_by_id(conn, project_id)
        return str(project["customer_external_id"]) if project else None

    return db.transaction(work, provider=deps.get_provider())


def _authorize_read(project_id: str) -> None:
    """A checklist/item/acceptance read — ``readProjectData`` on the row's
    project (PM customer-scoping via the project)."""
    customer = _project_customer(project_id)
    if customer is None:
        raise domain.not_found("customer project", project_id)
    authorize(
        action="readProjectData",
        resource=_PROJECT_RECORD,
        resource_id=project_id,
        target_customer=customer,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _acceptance_project_scope(
    customer_filter: str | None,
) -> tuple[str | None, list[str] | None]:
    """The ``(customerProjectId filter, allowed project ids)`` pair for the
    acceptance collection read — the shared delivered sub-resource row-filter
    (``reads._subresource_project_ids``): a PM/PGM filtering by a project of an
    unassigned customer (or an unknown project) is refused 403 with no data;
    otherwise the query is narrowed to the caller's scoped project ids; admins,
    M2M clients and the read-only role see all."""
    return reads._subresource_project_ids(customer_project_filter=customer_filter)


# --------------------------------------------------------------------------
# Template CRUD (6.4)
# --------------------------------------------------------------------------


def list_project_checklist_template(request: TmfRequest) -> TmfResponse:
    """``GET /projectChecklistTemplate`` — admin/PGM-readable; validates the
    contract query parameters (``fields=`` allow-list; enum ``kind``; boolean
    ``active``)."""
    offset, limit = parse_paging(request)
    fields = parse_fields(request, domain.PROJECT_CHECKLIST_TEMPLATE_FIELDS)
    kind = _enum_filter(request, "kind", checklists_domain.KINDS)
    active = parse_bool_filter(request, "active")
    _authorize_template()
    total, rows = checklists_domain.list_templates(
        deps.get_provider(), offset=offset, limit=limit, kind=kind, active=active
    )
    items = apply_fields(
        [_template_resource(row) for row in rows],
        fields,
        domain.PROJECT_CHECKLIST_TEMPLATE_REQUIRED,
    )
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


def get_project_checklist_template(request: TmfRequest) -> TmfResponse:
    """``GET /projectChecklistTemplate/{id}``."""
    _authorize_template()
    template_id = str(uuid_or_404(path_id(request, "projectChecklistTemplate")))
    row = checklists_domain.get_template(deps.get_provider(), template_id)
    if row is None:
        raise domain.not_found("checklist template", template_id)
    return TmfResponse(200, _template_resource(row))


def create_project_checklist_template(request: TmfRequest) -> TmfResponse:
    """``POST /projectChecklistTemplate`` — items inline on create, immutable
    after; a closure template without a mandatory ``customerAcceptance`` item
    is 400 ``ClosureAcceptanceItemRequired`` (nothing written, no audit row);
    audited (TM-5)."""
    _authorize_template()
    if request.json is None:
        raise domain.invalid_input("a projectChecklistTemplate body is required")
    try:
        body = ProjectChecklistTemplateCreate.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    if body.kind not in ("handoff", "closure"):
        raise domain.invalid_input("kind must be one of handoff, closure")
    if not body.name.strip():
        raise domain.invalid_input("name must not be empty")
    row = checklists_domain.create_template(
        deps.get_provider(),
        kind=body.kind,
        name=body.name,
        priority=body.priority,
        active=body.active,
        items=[
            {
                "label": item.label,
                "mandatory": item.mandatory,
                "item_key": item.itemKey,
                "default_owner_user_id": item.defaultOwnerUserId,
            }
            for item in body.items
        ],
    )
    return TmfResponse(
        201,
        _template_resource(row),
        headers={"Location": f"{BASE_PATH}/projectChecklistTemplate/{row['id']}"},
    )


def patch_project_checklist_template(request: TmfRequest) -> TmfResponse:
    """``PATCH /projectChecklistTemplate/{id}`` — ``name``/``active`` only (the
    items are immutable); the update re-validates the closure invariant against
    the stored items (400 ``ClosureAcceptanceItemRequired``, nothing changed);
    audited (TM-5)."""
    _authorize_template()
    template_id = str(uuid_or_404(path_id(request, "projectChecklistTemplate")))
    if request.json is None:
        raise domain.invalid_input("a merge-patch body is required")
    existing = checklists_domain.get_template(deps.get_provider(), template_id)
    if existing is None:
        raise domain.not_found("checklist template", template_id)
    try:
        body = ProjectChecklistTemplatePatch.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    if not body.model_fields_set:
        raise domain.invalid_input("at least one patchable field is required")
    name = body.name if body.name is not None else str(existing["name"])
    active = body.active if body.active is not None else bool(existing["active"])
    row = checklists_domain.update_template(
        deps.get_provider(), template_id=template_id, name=name, active=active
    )
    return TmfResponse(200, _template_resource(row))


def delete_project_checklist_template(request: TmfRequest) -> TmfResponse:
    """``DELETE /projectChecklistTemplate/{id}`` — refused 409 ``TemplateInUse``
    once instantiated; audited (TM-5)."""
    _authorize_template()
    template_id = str(uuid_or_404(path_id(request, "projectChecklistTemplate")))
    existing = checklists_domain.get_template(deps.get_provider(), template_id)
    if existing is None:
        raise domain.not_found("checklist template", template_id)
    checklists_domain.delete_template(deps.get_provider(), template_id=template_id)
    return TmfResponse(204, None)


# --------------------------------------------------------------------------
# Checklist / item reads (6.4)
# --------------------------------------------------------------------------


def list_project_checklist(request: TmfRequest) -> TmfResponse:
    """``GET /projectChecklist`` — filters ``customerProjectId`` + ``kind``
    (contract query parameters validated: ``fields=`` allow-list, non-empty
    ``customerProjectId``, enum ``kind``). PM customer-scoping applies via each
    checklist's project: filtering by a project of an unassigned customer is
    refused 403 (no data) and an unfiltered read is row-filtered to the
    caller's scoped project ids."""
    offset, limit = parse_paging(request)
    fields = parse_fields(request, domain.PROJECT_CHECKLIST_FIELDS)
    customer = parse_filter(request, "customerProjectId")
    kind = _enum_filter(request, "kind", checklists_domain.KINDS)
    authorize(
        action="readProjectData",
        resource="ProjectCollection",
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    customer, project_ids = reads._subresource_project_ids(
        customer_project_filter=customer
    )
    total, rows = checklists_domain.list_checklists(
        deps.get_provider(),
        offset=offset,
        limit=limit,
        customer_project_id=customer,
        customer_project_ids=project_ids,
        kind=kind,
    )
    items = apply_fields(
        [_checklist_resource(row) for row in rows],
        fields,
        domain.PROJECT_CHECKLIST_REQUIRED,
    )
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


def get_project_checklist(request: TmfRequest) -> TmfResponse:
    """``GET /projectChecklist/{id}``."""
    checklist_id = str(uuid_or_404(path_id(request, "projectChecklist")))
    row = checklists_domain.get_checklist(deps.get_provider(), checklist_id)
    if row is None:
        raise domain.not_found("checklist", checklist_id)
    _authorize_read(str(row["customer_project_id"]))
    return TmfResponse(200, _checklist_resource(row))


def _checklist_item_scope(
    checklist_filter: str | None,
) -> tuple[str | None, list[str] | None]:
    """The ``(projectChecklistId filter, allowed checklist ids)`` pair for the
    checklist-item collection read.

    A caller filtering by a checklist whose project belongs to an unassigned
    customer (or an unknown checklist) is refused 403 with no data; otherwise
    the query is narrowed to the checklists of the caller's scoped projects
    (resolved through each item's checklist's ``customer_project_id``).
    Admins, M2M clients and the read-only role see all.
    """
    if not reads.row_filter_applies():
        return checklist_filter, None
    if checklist_filter is not None:
        checklist = checklists_domain.get_checklist(
            deps.get_provider(), checklist_filter
        )
        if checklist is None:
            raise domain.forbidden()
        project_filter = str(checklist["customer_project_id"])
        # Delegates the customer-scope check (unknown/unassigned project → 403).
        reads._subresource_project_ids(customer_project_filter=project_filter)
        return checklist_filter, None
    _filter, project_ids = reads._subresource_project_ids(customer_project_filter=None)
    return None, checklists_domain.checklist_ids_for_projects(
        deps.get_provider(), project_ids or []
    )


def list_project_checklist_item(request: TmfRequest) -> TmfResponse:
    """``GET /projectChecklistItem`` — filters ``projectChecklistId`` +
    ``state`` (contract query parameters validated: ``fields=`` allow-list,
    non-empty ``projectChecklistId``, enum ``state``). PM customer-scoping
    applies via each item's checklist's project: filtering by a checklist of an
    unassigned customer is refused 403 (no data) and an unfiltered read is
    row-filtered to the caller's scoped project ids."""
    offset, limit = parse_paging(request)
    fields = parse_fields(request, domain.PROJECT_CHECKLIST_ITEM_FIELDS)
    checklist_id = parse_filter(request, "projectChecklistId")
    state = _enum_filter(request, "state", _CHECKLIST_ITEM_STATES)
    authorize(
        action="readProjectData",
        resource="ProjectCollection",
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    checklist_id, checklist_ids = _checklist_item_scope(checklist_id)
    total, rows = checklists_domain.list_checklist_items(
        deps.get_provider(),
        offset=offset,
        limit=limit,
        project_checklist_id=checklist_id,
        project_checklist_ids=checklist_ids,
        state=state,
    )
    items = apply_fields(
        [_checklist_item_resource(row) for row in rows],
        fields,
        domain.PROJECT_CHECKLIST_ITEM_REQUIRED,
    )
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


def get_project_checklist_item(request: TmfRequest) -> TmfResponse:
    """``GET /projectChecklistItem/{id}``."""
    item_id = str(uuid_or_404(path_id(request, "projectChecklistItem")))
    row = checklists_domain.get_checklist_item(deps.get_provider(), item_id)
    if row is None:
        raise domain.not_found("checklist item", item_id)
    checklist = checklists_domain.get_checklist(
        deps.get_provider(), str(row["project_checklist_id"])
    )
    if checklist is None:
        # SEC-02 / CR-7: fail closed when the parent checklist row is absent —
        # never return an item without resolving and authorizing its project.
        raise domain.not_found("checklist", str(row["project_checklist_id"]))
    _authorize_read(str(checklist["customer_project_id"]))
    return TmfResponse(200, _checklist_item_resource(row))


# --------------------------------------------------------------------------
# Completion + acceptance (6.4)
# --------------------------------------------------------------------------


def complete_project_checklist_item(request: TmfRequest) -> TmfResponse:
    """``POST /projectChecklistItem/{id}/complete`` — idempotent; the reserved
    ``customerAcceptance`` item captures the immutable acceptance in the same
    transaction."""
    item_id = str(uuid_or_404(path_id(request, "projectChecklistItem")))
    evidence_reference: str | None = None
    if request.json is not None:
        try:
            body = ProjectChecklistItemCompleteCommand.model_validate(request.json)
        except ValidationError as exc:
            raise _validation_error(exc) from exc
        evidence_reference = body.evidenceReference

    item_row = checklists_domain.get_checklist_item(deps.get_provider(), item_id)
    if item_row is None:
        raise domain.not_found("checklist item", item_id)
    checklist = checklists_domain.get_checklist(
        deps.get_provider(), str(item_row["project_checklist_id"])
    )
    if checklist is None:  # pragma: no cover — the item references it
        raise domain.not_found("checklist", str(item_row["project_checklist_id"]))
    project_id = str(checklist["customer_project_id"])

    # Load the project, authorize on it (owner / supervising PGM / admin — the
    # Cedar ``targetOwner`` is the project's current owner), then the uniform
    # closed-project guard.
    project = db.transaction(
        lambda conn: repository.get_project_by_id(conn, project_id),
        provider=deps.get_provider(),
    )
    if project is None:  # pragma: no cover
        raise domain.not_found("customer project", project_id)
    owner = project.get("owner_user_id")
    extra: dict[str, Any] = {}
    if owner is not None:
        extra["targetOwner"] = owner
    authorize(
        action=_ASSIGNMENT_ACTION,
        resource=_PROJECT_RECORD,
        resource_id=project_id,
        target_customer=str(project["customer_external_id"]),
        extra_context=extra,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    assignment_domain.ensure_project_open(project)

    updated, outbox = checklists_domain.complete_checklist_item(
        deps.get_provider(),
        item_id=item_id,
        actor=_actor(),
        evidence_reference=evidence_reference,
    )
    events.publish_rows(outbox, provider=deps.get_provider())
    return TmfResponse(200, _checklist_item_resource(updated))


def list_project_acceptance(request: TmfRequest) -> TmfResponse:
    """``GET /projectAcceptance`` — filter ``customerProjectId``; the read path
    is not gated by project state (retrievable after closure). PM
    customer-scoping applies: filtering by a project of a customer the caller
    does not cover is refused 403 (no data) and an unfiltered read is
    row-filtered to the caller's assigned customers. Validates the contract
    query parameters (``fields=`` allow-list; non-empty ``customerProjectId``)."""
    offset, limit = parse_paging(request)
    fields = parse_fields(request, domain.PROJECT_ACCEPTANCE_FIELDS)
    customer = parse_filter(request, "customerProjectId")
    authorize(
        action="readProjectData",
        resource="ProjectCollection",
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    customer, project_ids = _acceptance_project_scope(customer)
    total, rows = checklists_domain.list_acceptances(
        deps.get_provider(),
        offset=offset,
        limit=limit,
        customer_project_id=customer,
        customer_project_ids=project_ids,
    )
    items = apply_fields(
        [_acceptance_resource(row) for row in rows],
        fields,
        domain.PROJECT_ACCEPTANCE_REQUIRED,
    )
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


def get_project_acceptance(request: TmfRequest) -> TmfResponse:
    """``GET /projectAcceptance/{id}`` — retrievable unchanged after closure."""
    acceptance_id = str(uuid_or_404(path_id(request, "projectAcceptance")))
    row = checklists_domain.get_acceptance(deps.get_provider(), acceptance_id)
    if row is None:
        raise domain.not_found("project acceptance", acceptance_id)
    _authorize_read(str(row["customer_project_id"]))
    return TmfResponse(200, _acceptance_resource(row))


def _immutable_refusal() -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT,
        reason="ImmutableRecord",
        message="The customer-acceptance record is immutable",
    )


def patch_project_acceptance(request: TmfRequest) -> TmfResponse:
    """``PATCH /projectAcceptance/{id}`` — **always refused** 409
    ``ImmutableRecord`` (the record is immutable; declared so the immutability
    guarantee is contract-testable)."""
    raise _immutable_refusal()


def delete_project_acceptance(request: TmfRequest) -> TmfResponse:
    """``DELETE /projectAcceptance/{id}`` — **always refused** 409
    ``ImmutableRecord``."""
    raise _immutable_refusal()


# --------------------------------------------------------------------------
# tmf_handler wiring
# --------------------------------------------------------------------------

list_project_checklist_template_handler = tmf_handler(
    list_project_checklist_template,
    handler_name="projectChecklistTemplate.list",
    auth=auth_config(),
)
create_project_checklist_template_handler = tmf_handler(
    create_project_checklist_template,
    idempotency=IdempotencySpec(required=True),
    handler_name="projectChecklistTemplate.create",
    auth=auth_config(),
)
get_project_checklist_template_handler = tmf_handler(
    get_project_checklist_template,
    handler_name="projectChecklistTemplate.get",
    auth=auth_config(),
)
patch_project_checklist_template_handler = tmf_handler(
    patch_project_checklist_template,
    idempotency=IdempotencySpec(required=True),
    handler_name="projectChecklistTemplate.patch",
    auth=auth_config(),
)
delete_project_checklist_template_handler = tmf_handler(
    delete_project_checklist_template,
    idempotency=IdempotencySpec(required=True),
    handler_name="projectChecklistTemplate.delete",
    auth=auth_config(),
)
list_project_checklist_handler = tmf_handler(
    list_project_checklist, handler_name="projectChecklist.list", auth=auth_config()
)
get_project_checklist_handler = tmf_handler(
    get_project_checklist, handler_name="projectChecklist.get", auth=auth_config()
)
list_project_checklist_item_handler = tmf_handler(
    list_project_checklist_item,
    handler_name="projectChecklistItem.list",
    auth=auth_config(),
)
get_project_checklist_item_handler = tmf_handler(
    get_project_checklist_item,
    handler_name="projectChecklistItem.get",
    auth=auth_config(),
)
complete_project_checklist_item_handler = tmf_handler(
    complete_project_checklist_item,
    idempotency=IdempotencySpec(required=True),
    handler_name="projectChecklistItem.complete",
    auth=auth_config(),
)
list_project_acceptance_handler = tmf_handler(
    list_project_acceptance, handler_name="projectAcceptance.list", auth=auth_config()
)
get_project_acceptance_handler = tmf_handler(
    get_project_acceptance, handler_name="projectAcceptance.get", auth=auth_config()
)
patch_project_acceptance_handler = tmf_handler(
    patch_project_acceptance,
    idempotency=IdempotencySpec(required=True),
    handler_name="projectAcceptance.patch",
    auth=auth_config(),
)
delete_project_acceptance_handler = tmf_handler(
    delete_project_acceptance,
    idempotency=IdempotencySpec(required=True),
    handler_name="projectAcceptance.delete",
    auth=auth_config(),
)
