"""Project-assignment + rule-CRUD handlers (add-pm-assignment-and-checklists,
tasks 6.2 + 6.3; design › Workflows › Common command envelope).

Every ownership command follows the **common command envelope** (design ›
Workflows): authenticate (the ``tmf_handler``) → require ``Idempotency-Key``
(the shared principal-scoped ``IdempotencyGateway`` — a replay returns the
original result **without re-running the transaction**) → load the target row
(404; the TM-4 accepted existence oracle) → authorize via Cedar fail-closed
(claim always on the role-only ``UnassignedQueue`` permit, owned row included
— DEPLOY-09; assign/transfer pick ``UnassignedQueue`` for an unassigned
project and ``ProjectRecord`` with ``manageProjectAssignment`` for an owned
one) → the closed-project guard (409 ``ProjectClosed``) → the target
customer-coverage guard (TM-2 — 400 ``InvalidTarget``) → one DSQL transaction
→ reply with the refreshed resource and publish-after-commit (a publish
failure never fails the command).

The rule CRUD (``projectAssignmentRule``) carries the TM-3 scoping context —
the handler passes the rule row's ``customer_external_id`` and ``targetUserId``
as Cedar context; the new ``ProjectAssignmentRule`` permit allows a PGM only
for supervised-coverage customers AND supervised-PM targets (403 before any
write). Every rule mutation writes one ``identity_audit_entry`` row in the same
transaction (TM-5 — via the domain service).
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

from project_management import deps, domain, events, repository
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
    "assign_customer_project_handler",
    "claim_customer_project_handler",
    "create_project_assignment_rule_handler",
    "delete_project_assignment_rule_handler",
    "get_project_assignment_rule_handler",
    "list_project_assignment_rule_handler",
    "list_unassigned_queue_handler",
    "mark_project_ready_for_execution_handler",
    "patch_project_assignment_rule_handler",
    "transfer_customer_project_handler",
]

_ASSIGNMENT_ACTION = "manageProjectAssignment"
_UNASSIGNED_QUEUE = "UnassignedQueue"
_PROJECT_RECORD = "ProjectRecord"
_RULE_RESOURCE = "ProjectAssignmentRule"


# --------------------------------------------------------------------------
# Boundary models (closed — an unknown key is a 400)
# --------------------------------------------------------------------------


class ProjectAssignmentCommand(BaseModel):
    """The assign/transfer command body (contract › ProjectAssignmentCommand —
    closed against ``{targetOwner}``)."""

    model_config = ConfigDict(extra="forbid")

    targetOwner: str


class ProjectAssignmentRuleCreate(BaseModel):
    """The rule create body (contract › ProjectAssignmentRuleCreate)."""

    model_config = ConfigDict(extra="forbid")

    priority: int
    customerExternalId: str
    targetUserId: str
    active: bool = True


class ProjectAssignmentRulePatch(BaseModel):
    """The rule patch body (contract › ProjectAssignmentRulePatch — the
    patchable set ``priority``/``customerExternalId``/``targetUserId``/
    ``active``)."""

    model_config = ConfigDict(extra="forbid")

    priority: int | None = None
    customerExternalId: str | None = None
    targetUserId: str | None = None
    active: bool | None = None


# --------------------------------------------------------------------------
# Envelope helpers
# --------------------------------------------------------------------------


def _actor() -> str:
    """The authenticated principal (fail closed — never anonymous)."""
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


def _load_project(project_id: str) -> dict[str, Any]:
    """Envelope step 3: load the target row (404 if absent) — the decision
    context **is** the row's customer/owner (the TM-4 accepted oracle)."""
    row = db.transaction(
        lambda conn: repository.get_project_by_id(conn, project_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise domain.not_found("customer project", project_id)
    return row


def _authorize_assignment(row: dict[str, Any], *, mode: str) -> None:
    """Envelope step 4: authorize — decide ``manageProjectAssignment``
    fail-closed. **Claim** always authorizes on the role-only
    ``UnassignedQueue`` permit, whatever the loaded row's owner, with no
    ``targetOwner`` context (DEPLOY-09): a staggered loser that loads the
    now-owned row still reaches the conditional claim and its 409
    ``AlreadyClaimed``. **Assign/transfer** pick the resource from the loaded
    row (``UnassignedQueue`` for an unassigned project, ``ProjectRecord`` for
    an owned one) and pass the row's **current** owner as the Cedar context
    ``targetOwner`` (design: the handlers resolve ``targetCustomer``/
    ``targetOwner`` from the loaded row), so the owning-PM / supervising-PGM
    permits key off who owns it now — the previous owner loses modify rights
    on their very next request."""
    if mode == "claim":
        authorize(
            action=_ASSIGNMENT_ACTION,
            resource=_UNASSIGNED_QUEUE,
            resource_id=str(row["id"]),
            target_customer=str(row["customer_external_id"]),
            vp_client=deps.get_vp_client(),
            provider=deps.get_provider(),
        )
        return
    owner = row.get("owner_user_id")
    resource = _UNASSIGNED_QUEUE if owner is None else _PROJECT_RECORD
    # ``targetOwner`` is the row's current owner; an unassigned project has
    # none, and the Cedar context cannot carry a null — omit the key (the
    # UnassignedQueue permit is role-based and never references it).
    extra: dict[str, Any] = {}
    if owner is not None:
        extra["targetOwner"] = owner
    authorize(
        action=_ASSIGNMENT_ACTION,
        resource=resource,
        resource_id=str(row["id"]),
        target_customer=str(row["customer_external_id"]),
        extra_context=extra,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _closed_guard(row: dict[str, Any]) -> None:
    """Envelope step 5: the uniform closed-project precondition (409 after
    Cedar — an unauthorized caller never reaches a guard's named state)."""
    assignment_domain.ensure_project_open(row)


def _project_resource(row: dict[str, Any]) -> dict[str, Any]:
    return events.project_to_resource(row, BASE_PATH)


# --------------------------------------------------------------------------
# The unassigned queue (6.2)
# --------------------------------------------------------------------------


def list_unassigned_queue(request: TmfRequest) -> TmfResponse:
    """``GET /unassignedQueue`` — the owner-less claim pool (FIFO). Readable by
    PM / PGM / admin (the ``UnassignedQueue`` Cedar permit); any other role is
    refused 403 with no entries disclosed. Each entry is the summary-only
    ``UnassignedQueueEntry`` resource (no sites, tasks or other project
    detail); ``fields=`` validates against ``UnassignedQueueEntryFields``."""
    offset, limit = parse_paging(request)
    fields = parse_fields(request, domain.UNASSIGNED_QUEUE_ENTRY_FIELDS)
    authorize(
        action="readProjectData",
        resource=_UNASSIGNED_QUEUE,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    total, rows = assignment_domain.list_unassigned_projects(
        deps.get_provider(), offset=offset, limit=limit
    )
    items = [events.unassigned_queue_entry_to_resource(row, BASE_PATH) for row in rows]
    return TmfResponse(
        200,
        apply_fields(items, fields, domain.UNASSIGNED_QUEUE_ENTRY_REQUIRED),
        headers=page_headers(total, len(items)),
    )


# --------------------------------------------------------------------------
# claim / assign / transfer (6.2)
# --------------------------------------------------------------------------


def _run_assignment(
    request: TmfRequest,
    *,
    mode: str,
    parse_target: bool,
) -> TmfResponse:
    """The shared claim/assign/transfer envelope. ``mode`` is ``claim``,
    ``assign`` or ``transfer``; ``parse_target`` is False for claim (no body —
    the caller claims for themselves)."""
    project_id = str(uuid_or_404(path_id(request, "customerProject")))
    target_owner = _actor()
    if parse_target:
        if request.json is None:
            raise domain.invalid_input("a command body is required")
        try:
            body = ProjectAssignmentCommand.model_validate(request.json)
        except ValidationError as exc:
            raise _validation_error(exc) from exc
        if not body.targetOwner.strip():
            raise domain.invalid_input("targetOwner must not be empty")
        target_owner = body.targetOwner

    row = _load_project(project_id)
    _authorize_assignment(row, mode=mode)
    _closed_guard(row)
    # Envelope step 6: the TM-2 coverage guard — claim validates the CALLER,
    # assign/transfer validate the targetOwner.
    assignment_domain.validate_assignment_target(
        deps.get_provider(),
        user_id=target_owner,
        customer_external_id=str(row["customer_external_id"]),
    )

    if mode == "claim":
        updated, outbox = assignment_domain.claim_project(
            deps.get_provider(), project_id=project_id, actor=target_owner
        )
    elif mode == "assign":
        updated, outbox = assignment_domain.assign_project(
            deps.get_provider(),
            project_id=project_id,
            target_owner=target_owner,
            actor=_actor(),
            previous_owner=row.get("owner_user_id"),
        )
    else:
        updated, outbox = assignment_domain.transfer_project(
            deps.get_provider(),
            project_id=project_id,
            target_owner=target_owner,
            actor=_actor(),
            previous_owner=row.get("owner_user_id"),
        )
    events.publish_rows(outbox, provider=deps.get_provider())
    return TmfResponse(200, _project_resource(updated))


def claim_customer_project(request: TmfRequest) -> TmfResponse:
    """``POST /customerProject/{id}/claim`` — claim for the caller."""
    return _run_assignment(request, mode="claim", parse_target=False)


def assign_customer_project(request: TmfRequest) -> TmfResponse:
    """``POST /customerProject/{id}/assign`` — manual assign to ``targetOwner``."""
    return _run_assignment(request, mode="assign", parse_target=True)


def transfer_customer_project(request: TmfRequest) -> TmfResponse:
    """``POST /customerProject/{id}/transfer`` — transfer to ``targetOwner``."""
    return _run_assignment(request, mode="transfer", parse_target=True)


# --------------------------------------------------------------------------
# readiness gate (6.2)
# --------------------------------------------------------------------------


def mark_project_ready_for_execution(request: TmfRequest) -> TmfResponse:
    """``POST /customerProject/{id}/readyForExecution`` — the handoff-checklist
    gate. A refusal names the open mandatory items (409
    ``OpenMandatoryChecklistItems`` + ``openItems[]``); re-running after ready
    is an idempotent 200."""
    project_id = str(uuid_or_404(path_id(request, "customerProject")))
    row = _load_project(project_id)
    owner = row.get("owner_user_id")
    extra: dict[str, Any] = {}
    if owner is not None:
        extra["targetOwner"] = owner
    authorize(
        action=_ASSIGNMENT_ACTION,
        resource=_PROJECT_RECORD,
        resource_id=project_id,
        target_customer=str(row["customer_external_id"]),
        extra_context=extra,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    _closed_guard(row)
    updated = checklists_domain.mark_ready_for_execution(
        deps.get_provider(), project_id=project_id
    )
    return TmfResponse(200, _project_resource(updated))


# --------------------------------------------------------------------------
# Rule CRUD (6.3 — TM-3 scoping + TM-5 audit)
# --------------------------------------------------------------------------


def _rule_resource(row: dict[str, Any]) -> dict[str, Any]:
    resource_id = str(row["id"])
    return {
        "id": resource_id,
        "href": f"{BASE_PATH}/projectAssignmentRule/{resource_id}",
        "@type": "ProjectAssignmentRule",
        "priority": row["priority"],
        "customerExternalId": row["customer_external_id"],
        "targetUserId": row["target_user_id"],
        "active": row["active"],
    }


def _authorize_rule_values(
    customer: str, target: str, *, rule_id: str | None = None
) -> None:
    """The TM-3 scoping decision for a rule carrying ``customer``/``target``.
    The ``ProjectAssignmentRule`` permit allows a PGM only for
    supervised-coverage customers AND supervised-PM targets (403 before any
    write); admins ride the delivered blanket."""
    authorize(
        action=_ASSIGNMENT_ACTION,
        resource=_RULE_RESOURCE,
        resource_id=rule_id,
        target_customer=customer,
        extra_context={"targetUserId": target},
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _authorize_rule(
    rule_row: dict[str, Any] | None, *, create: bool, body: dict[str, Any] | None
) -> None:
    """The TM-3 scoping decision. For a create, the context comes from the
    request body; for an update/delete, from the existing rule row. The
    ``ProjectAssignmentRule`` permit allows a PGM only for supervised-coverage
    customers AND supervised-PM targets (403 before any write); admins ride the
    delivered blanket."""
    if rule_row is not None:
        _authorize_rule_values(
            str(rule_row["customer_external_id"]),
            str(rule_row["target_user_id"]),
            rule_id=str(rule_row["id"]),
        )
    else:
        _authorize_rule_values(
            str((body or {})["customerExternalId"]),
            str((body or {})["targetUserId"]),
        )


def list_project_assignment_rule(request: TmfRequest) -> TmfResponse:
    """``GET /projectAssignmentRule`` — admin/PGM-readable (the accepted
    residual: PGM rule reads are unscoped configuration metadata). Validates
    the contract query parameters (``fields=`` allow-list; boolean ``active``;
    non-empty ``customerExternalId``)."""
    offset, limit = parse_paging(request)
    fields = parse_fields(request, domain.PROJECT_ASSIGNMENT_RULE_FIELDS)
    active = parse_bool_filter(request, "active")
    customer = parse_filter(request, "customerExternalId")
    authorize(
        action=_ASSIGNMENT_ACTION,
        resource=_RULE_RESOURCE,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    total, rows = assignment_domain.list_rules(
        deps.get_provider(),
        offset=offset,
        limit=limit,
        active=active,
        customer_external_id=customer,
    )
    items = apply_fields(
        [_rule_resource(row) for row in rows],
        fields,
        domain.PROJECT_ASSIGNMENT_RULE_REQUIRED,
    )
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


def get_project_assignment_rule(request: TmfRequest) -> TmfResponse:
    """``GET /projectAssignmentRule/{id}``."""
    authorize(
        action=_ASSIGNMENT_ACTION,
        resource=_RULE_RESOURCE,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    rule_id = str(uuid_or_404(path_id(request, "projectAssignmentRule")))
    row = assignment_domain.get_rule(deps.get_provider(), rule_id)
    if row is None:
        raise domain.not_found("project assignment rule", rule_id)
    return TmfResponse(200, _rule_resource(row))


def create_project_assignment_rule(request: TmfRequest) -> TmfResponse:
    """``POST /projectAssignmentRule`` — TM-3 scoped; audited (TM-5)."""
    if request.json is None:
        raise domain.invalid_input("a projectAssignmentRule body is required")
    try:
        body = ProjectAssignmentRuleCreate.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    if not body.customerExternalId.strip() or not body.targetUserId.strip():
        raise domain.invalid_input(
            "customerExternalId and targetUserId must not be empty"
        )
    _authorize_rule(None, create=True, body=request.json)
    try:
        row = assignment_domain.create_rule(
            deps.get_provider(),
            priority=body.priority,
            customer_external_id=body.customerExternalId,
            target_user_id=body.targetUserId,
            active=body.active,
            actor=_actor(),
        )
    except Exception as exc:
        if _is_unique_violation(exc):
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="Conflict",
                message=f"priority {body.priority} is already used by another rule",
            ) from exc
        raise
    return TmfResponse(
        201,
        _rule_resource(row),
        headers={"Location": f"{BASE_PATH}/projectAssignmentRule/{row['id']}"},
    )


def _is_unique_violation(exc: BaseException) -> bool:
    import psycopg.errors

    return isinstance(exc, psycopg.errors.UniqueViolation)


def patch_project_assignment_rule(request: TmfRequest) -> TmfResponse:
    """``PATCH /projectAssignmentRule/{id}`` — merge-patch; TM-3 scoped;
    audited (TM-5)."""
    rule_id = str(uuid_or_404(path_id(request, "projectAssignmentRule")))
    if request.json is None:
        raise domain.invalid_input("a merge-patch body is required")
    existing = assignment_domain.get_rule(deps.get_provider(), rule_id)
    if existing is None:
        raise domain.not_found("project assignment rule", rule_id)
    _authorize_rule(existing, create=False, body=None)
    try:
        body = ProjectAssignmentRulePatch.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    if not body.model_fields_set:
        raise domain.invalid_input("at least one patchable field is required")
    merged_priority: int = (
        body.priority if body.priority is not None else int(existing["priority"])
    )
    merged_customer: str = (
        body.customerExternalId
        if body.customerExternalId is not None
        else str(existing["customer_external_id"])
    )
    merged_target: str = (
        body.targetUserId
        if body.targetUserId is not None
        else str(existing["target_user_id"])
    )
    merged_active: bool = (
        body.active if body.active is not None else bool(existing["active"])
    )
    # CR-1 / TM-3: reject an empty merged customer/target (contract minLength 1),
    # then authorize the **resulting** rule values — not only the pre-patch row —
    # so a PGM cannot retarget an in-scope rule to an out-of-scope customer or
    # an unsupervised PM (403 before any write).
    if not merged_customer.strip() or not merged_target.strip():
        raise domain.invalid_input(
            "customerExternalId and targetUserId must not be empty"
        )
    _authorize_rule_values(merged_customer, merged_target, rule_id=rule_id)
    try:
        row = assignment_domain.update_rule(
            deps.get_provider(),
            rule_id=rule_id,
            priority=merged_priority,
            customer_external_id=merged_customer,
            target_user_id=merged_target,
            active=merged_active,
        )
    except Exception as exc:
        if _is_unique_violation(exc):
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="Conflict",
                message=f"priority {merged_priority} is already used by another rule",
            ) from exc
        raise
    return TmfResponse(200, _rule_resource(row))


def delete_project_assignment_rule(request: TmfRequest) -> TmfResponse:
    """``DELETE /projectAssignmentRule/{id}`` — TM-3 scoped; audited (TM-5)."""
    rule_id = str(uuid_or_404(path_id(request, "projectAssignmentRule")))
    existing = assignment_domain.get_rule(deps.get_provider(), rule_id)
    if existing is None:
        raise domain.not_found("project assignment rule", rule_id)
    _authorize_rule(existing, create=False, body=None)
    assignment_domain.delete_rule(deps.get_provider(), rule_id=rule_id)
    return TmfResponse(204, None)


# --------------------------------------------------------------------------
# tmf_handler wiring (auth required-by-default; commands carry the gateway)
# --------------------------------------------------------------------------

list_unassigned_queue_handler = tmf_handler(
    list_unassigned_queue, handler_name="unassignedQueue.list", auth=auth_config()
)
claim_customer_project_handler = tmf_handler(
    claim_customer_project,
    idempotency=IdempotencySpec(required=True),
    handler_name="customerProject.claim",
    auth=auth_config(),
)
assign_customer_project_handler = tmf_handler(
    assign_customer_project,
    idempotency=IdempotencySpec(required=True),
    handler_name="customerProject.assign",
    auth=auth_config(),
)
transfer_customer_project_handler = tmf_handler(
    transfer_customer_project,
    idempotency=IdempotencySpec(required=True),
    handler_name="customerProject.transfer",
    auth=auth_config(),
)
mark_project_ready_for_execution_handler = tmf_handler(
    mark_project_ready_for_execution,
    idempotency=IdempotencySpec(required=True),
    handler_name="customerProject.readyForExecution",
    auth=auth_config(),
)
list_project_assignment_rule_handler = tmf_handler(
    list_project_assignment_rule,
    handler_name="projectAssignmentRule.list",
    auth=auth_config(),
)
create_project_assignment_rule_handler = tmf_handler(
    create_project_assignment_rule,
    idempotency=IdempotencySpec(required=True),
    handler_name="projectAssignmentRule.create",
    auth=auth_config(),
)
get_project_assignment_rule_handler = tmf_handler(
    get_project_assignment_rule,
    handler_name="projectAssignmentRule.get",
    auth=auth_config(),
)
patch_project_assignment_rule_handler = tmf_handler(
    patch_project_assignment_rule,
    idempotency=IdempotencySpec(required=True),
    handler_name="projectAssignmentRule.patch",
    auth=auth_config(),
)
delete_project_assignment_rule_handler = tmf_handler(
    delete_project_assignment_rule,
    idempotency=IdempotencySpec(required=True),
    handler_name="projectAssignmentRule.delete",
    auth=auth_config(),
)
