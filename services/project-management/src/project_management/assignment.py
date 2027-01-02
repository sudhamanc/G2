"""Project-assignment + rule-CRUD handlers (add-pm-assignment-and-checklists,
tasks 6.2 + 6.3; assign-projects-through-user-groups, task 4.3; design ›
Workflows › Common command envelope, D3, D4, D5, D6, D13, Error model).

Every ownership command follows the **common command envelope** (design ›
Workflows): authenticate (the ``tmf_handler``) → require ``Idempotency-Key``
(the shared principal-scoped ``IdempotencyGateway`` — a replay returns the
original result **without re-running the transaction** and a refused command
does not consume its key) → boundary validation (closed Pydantic models) →
load the target row (404; the TM-4 accepted existence oracle) → **row-derived
Cedar decision** (D4): a claim decides on the delivered role-only
``UnassignedQueue`` for an unassigned or person-owned row and on ``GroupQueue``
with ``targetGroup = owner_group_id`` and the caller's ``memberGroups`` for a
group-owned row (ISS-1); assign/transfer decide on ``UnassignedQueue``
(unassigned), ``ProjectRecord`` (person-owned, ``targetOwner``), ``GroupQueue``
(group-owned: ``targetGroup``, the caller's ``memberGroups``/``administeredGroups``
and the target's ``targetUserGroups``) or ``GroupTarget`` (``targetGroupId`` —
no permit except ``adminFullAccess``) → the closed-project guard (409
``ProjectClosed``) → group existence (400 ``InvalidTarget``) → the eligibility
guard (TM-2 — 400 ``InvalidTarget`` naming the failing condition) → one DSQL
transaction → publish-after-commit → 200 with the refreshed resource and its
owner labels. A Cedar deny is re-raised 403 with the message selected by
``_denial_message`` over the already-resolved group context (ADV-1/ADV-7); no
second audit row is written (the policy helper audits the deny).

The rule CRUD (``projectAssignmentRule``) carries the TM-3 scoping context —
a person target passes ``extra_context={"targetUserId": ...}`` (byte-identical
to the delivered call) and a group target passes the dedicated
``target_group=`` keyword parameter with no ``targetUserId`` (the new
``context has targetUserId`` guard makes a program manager 403; an admin rides
the blanket). Every rule mutation writes one ``identity_audit_entry`` row in
the same transaction (TM-5 — via the domain service).

The two new reads (``GET /groupQueue`` and ``GET /assignmentTarget``) follow
the delivered TMF630 read conventions (paging headers, ``fields=`` selection,
fail closed): the group queue is authorized by ``readProjectData`` on
``GroupQueue`` (member, group admin or platform admin); the eligible-target
list reuses the assignment decision for the loaded row (``readAssignmentTarget``
on ``AssignmentTarget`` for a group-owned project read by its admin, the
delivered ``ProjectRecord``/``UnassignedQueue`` decisions for a person-owned or
unassigned project, the delivered task-transfer decision for a task, and
``manageProjectAssignment`` on ``GroupTarget`` for the admin-only group list).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from typing import Any, Literal

from aws_lambda_powertools import Metrics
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
from galaxy_common.directory import group_names
from galaxy_common.observability import get_correlation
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
    "assign_customer_project",
    "assign_customer_project_handler",
    "claim_customer_project",
    "claim_customer_project_handler",
    "create_project_assignment_rule",
    "create_project_assignment_rule_handler",
    "delete_project_assignment_rule",
    "delete_project_assignment_rule_handler",
    "get_project_assignment_rule",
    "get_project_assignment_rule_handler",
    "list_assignment_target",
    "list_assignment_target_handler",
    "list_group_queue",
    "list_group_queue_handler",
    "list_project_assignment_rule",
    "list_project_assignment_rule_handler",
    "list_unassigned_queue",
    "list_unassigned_queue_handler",
    "mark_project_ready_for_execution",
    "mark_project_ready_for_execution_handler",
    "patch_project_assignment_rule",
    "patch_project_assignment_rule_handler",
    "transfer_customer_project",
    "transfer_customer_project_handler",
]

_ASSIGNMENT_ACTION = "manageProjectAssignment"
_READ_ACTION = "readProjectData"
_READ_TARGET_ACTION = "readAssignmentTarget"
_UNASSIGNED_QUEUE = "UnassignedQueue"
_PROJECT_RECORD = "ProjectRecord"
_GROUP_QUEUE = "GroupQueue"
_GROUP_TARGET = "GroupTarget"
_ASSIGNMENT_TARGET = "AssignmentTarget"
_RULE_RESOURCE = "ProjectAssignmentRule"

#: The generic 403 wording (ADV-1: the message never discloses a group to a
#: caller who does not administer it).
_DENIAL_GENERIC = "Access denied by policy"

_logger = logging.getLogger(__name__)
_metrics = Metrics()


# --------------------------------------------------------------------------
# Boundary models (closed — an unknown key is a 400)
# --------------------------------------------------------------------------


class ProjectAssignmentCommand(BaseModel):
    """The assign/transfer command body (contract › ProjectAssignmentCommand —
    closed against ``{targetOwner, targetGroupId}``; exactly one target is
    required and validated by the handler)."""

    model_config = ConfigDict(extra="forbid")

    targetOwner: str | None = None
    targetGroupId: str | None = None


class AssignmentTargetQuery(BaseModel):
    """The ``GET /assignmentTarget`` scope/kind/search query parameters
    (closed — the two scope ids xor, ``kind`` default ``person``, ``search``)."""

    model_config = ConfigDict(extra="forbid")

    customerProjectId: str | None = None
    projectTaskId: str | None = None
    kind: Literal["person", "group"] = "person"
    search: str | None = None


class ProjectAssignmentRuleCreate(BaseModel):
    """The rule create body (contract › ProjectAssignmentRuleCreate — closed
    against ``{priority, customerExternalId, targetUserId, targetGroupId,
    active}``; exactly one target is validated by the domain helper)."""

    model_config = ConfigDict(extra="forbid")

    priority: int
    customerExternalId: str
    targetUserId: str | None = None
    targetGroupId: str | None = None
    active: bool = True


class ProjectAssignmentRulePatch(BaseModel):
    """The rule patch body (contract › ProjectAssignmentRulePatch — the
    patchable set ``priority``/``customerExternalId``/``targetUserId``/
    ``targetGroupId``/``active``; the merged target pair is validated)."""

    model_config = ConfigDict(extra="forbid")

    priority: int | None = None
    customerExternalId: str | None = None
    targetUserId: str | None = None
    targetGroupId: str | None = None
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


def _correlation_id() -> str | None:
    context = get_correlation()
    return context.correlation_id if context is not None else None


def _log_command_refusal(
    operation: str,
    *,
    project_id: str | None,
    task_id: str | None = None,
    reason: str,
) -> None:
    """One structured warning per handler-side refusal — operation, resource
    ids, reason and the correlation id only (never a display name or email)."""
    _logger.warning(
        "assignment command refused",
        extra={
            "operation": operation,
            "project_id": project_id,
            "task_id": task_id,
            "reason": reason,
            "correlation_id": _correlation_id(),
        },
    )


def _record_command_metric(mode: str, outcome: str) -> None:
    """The ``assignment_command`` metric with its ``mode`` and ``outcome``
    dimensions (a count per command outcome)."""
    _metrics.add_dimension("mode", mode)
    _metrics.add_dimension("outcome", outcome)
    _metrics.add_metric("assignment_command", "Count", 1)


def _record_command_refusal(
    mode: str, *, project_id: str | None, exc: TmfApiError
) -> None:
    if exc.kind is TmfErrorKind.AUTHENTICATION:
        return
    outcome = (
        "unavailable" if exc.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE else "refused"
    )
    _record_command_metric(mode, outcome)
    if exc.kind is TmfErrorKind.AUTHORIZATION:
        # A Cedar deny is already audited and logged by the policy helper.
        return
    _log_command_refusal(mode, project_id=project_id, reason=exc.reason)


def _group_label(provider: Any, group_id: str) -> str:
    """The group's display name for a group-scoped refusal message (the caller
    administers the group, so naming it is allowed — ADV-1); a directory
    failure falls back to the group identifier."""
    try:
        names = group_names([group_id], provider=provider)
    except Exception:  # noqa: BLE001 — fallback to the identifier, denial stands
        return group_id
    return names.get(group_id, group_id)


def _resolved_administered_groups(
    provider: Any, *, caller: str, already: Sequence[str] | None
) -> tuple[str, ...]:
    """The caller's administered groups for the refusal-message selection: the
    already-resolved tuple from the authorization inputs, or one lazy read on
    the deny path; a failure falls back to the empty tuple (the denial stands,
    the message stays generic)."""
    if already is not None:
        return tuple(already)
    try:
        scope = assignment_domain.group_read_authorization(provider, caller=caller)
    except Exception:  # noqa: BLE001 — fail-safe: generic message, deny stands
        return ()
    return tuple(scope.administered_groups)


def _denial_message(
    *,
    operation: str,
    caller: str,
    project_id: str | None = None,
    task_id: str | None = None,
    row: dict[str, Any] | None = None,
    target_owner: str | None = None,
    target_group_id: str | None = None,
    target_user_groups: Sequence[str] | None = None,
    administered_groups: Sequence[str] = (),
    group_label: str | None = None,
    named_group: str | None = None,
) -> str:
    """Choose the 403 message from the context already resolved (ADV-1).

    A message that names a user group (a group's name or group-scoped wording
    that identifies one) is emitted **only** when the caller's resolved
    ``administeredGroups`` contains the ``targetGroup`` in question; every
    other caller gets the generic ``Access denied by policy``. Messages that
    mention only the caller or the project/task id the caller already loaded
    are safe for any caller. For the non-member claim refusal (ISS-1) the
    failing condition is named in words without the group's identity
    (``Caller is not a member of the user group that owns project '<id>'``) —
    ADV-7, keeping ADV-1.
    """
    owner_group_id = (
        str(row["owner_group_id"])
        if row is not None and row.get("owner_group_id") is not None
        else None
    )
    owner_user_id = (
        str(row["owner_user_id"])
        if row is not None and row.get("owner_user_id") is not None
        else None
    )
    administered = {str(group_id) for group_id in administered_groups}

    if operation == "claim":
        if owner_group_id is not None:
            return (
                "Caller is not a member of the user group that owns project "
                f"'{project_id}'"
            )
        return _DENIAL_GENERIC

    if operation in ("assign", "transfer"):
        if target_group_id is not None:
            # GroupTarget decision — permitted only by the admin blanket.
            if target_group_id in administered:
                name = group_label or target_group_id
                return (
                    f"Assigning a project to user group '{name}' requires the "
                    "admin role"
                )
            return _DENIAL_GENERIC
        if owner_group_id is not None:
            # GroupQueue decision (a person target on a group-owned row).
            if owner_group_id in administered:
                target_groups = {
                    str(group_id) for group_id in (target_user_groups or ())
                }
                if owner_group_id not in target_groups:
                    name = group_label or owner_group_id
                    return (
                        f"User '{target_owner}' is not a member of user group '{name}'"
                    )
                return _DENIAL_GENERIC
            if administered:
                return (
                    f"Project '{project_id}' is not in the queue of a user group "
                    f"'{caller}' administers"
                )
            return _DENIAL_GENERIC
        if owner_user_id is not None:
            # ProjectRecord decision (a person target on a person-owned row).
            if operation == "transfer":
                return f"{caller} may not transfer a project it does not own or oversee"
            if administered:
                return (
                    f"Project '{project_id}' is owned by a person, not by a "
                    f"user group '{caller}' administers"
                )
            return _DENIAL_GENERIC
        return _DENIAL_GENERIC

    if operation == "groupQueue":
        if named_group is not None:
            return "Caller is not a member or administrator of that user group"
        return "Caller is not a member or administrator of any user group"

    if operation == "assignmentTarget":
        if task_id is not None:
            return f"Caller may not assign or transfer task '{task_id}'"
        return f"Caller may not assign or transfer project '{project_id}'"

    return _DENIAL_GENERIC


def _deny_claim(
    provider: Any,
    *,
    caller: str,
    row: dict[str, Any],
    project_id: str,
) -> None:
    """Re-raise a Cedar claim denial as the 403 with the selected message (no
    second audit row — the policy helper already wrote the denied entry)."""
    raise domain.forbidden(
        _denial_message(
            operation="claim",
            caller=caller,
            project_id=project_id,
            row=row,
        )
    )


def _deny_assignment(
    provider: Any,
    *,
    operation: str,
    caller: str,
    row: dict[str, Any],
    project_id: str,
    target_owner: str | None,
    target_group_id: str | None,
    administered_groups: Sequence[str] | None,
    target_user_groups: Sequence[str] | None,
) -> None:
    """Re-raise a Cedar assign/transfer denial as the 403 with the selected
    message (ADV-1). The administered groups come from the already-resolved
    authorization inputs when the row opted in; the group-scoped wording is
    chosen only when they contain the group in question, and the owning group's
    name is read only then."""
    owner_group_id = row.get("owner_group_id")
    owner_user_id = row.get("owner_user_id")
    if administered_groups is not None:
        administered = tuple(administered_groups)
    elif target_group_id is not None or owner_user_id is not None:
        administered = _resolved_administered_groups(
            provider, caller=caller, already=None
        )
    else:
        administered = ()
    group_for_label: str | None = None
    if target_group_id is not None:
        group_for_label = target_group_id
    elif owner_group_id is not None:
        group_for_label = str(owner_group_id)
    group_label: str | None = None
    if group_for_label is not None and group_for_label in set(administered):
        group_label = _group_label(provider, group_for_label)
    raise domain.forbidden(
        _denial_message(
            operation=operation,
            caller=caller,
            project_id=project_id,
            row=row,
            target_owner=target_owner,
            target_group_id=target_group_id,
            target_user_groups=target_user_groups,
            administered_groups=administered,
            group_label=group_label,
        )
    )


def _authorize_claim(
    provider: Any,
    *,
    caller: str,
    row: dict[str, Any],
    project_id: str,
) -> assignment_domain.ClaimAuthorization:
    """Envelope step 4 for a claim: the row-derived decision (ISS-1).

    The caller's memberships are resolved once by ``claim_authorization`` and
    reused for the Cedar ``memberGroups`` set and the claim SQL ``ANY(%s)``
    bind. Unassigned and person-owned rows decide on the role-only
    ``UnassignedQueue``; a group-owned row decides on ``GroupQueue`` with
    ``targetGroup = owner_group_id`` and the caller's ``memberGroups`` (set
    present even when empty). A Cedar deny is a 403 with the selected message.
    """
    auth = assignment_domain.claim_authorization(provider, caller=caller, row=row)
    try:
        authorize(
            action=_ASSIGNMENT_ACTION,
            resource=auth.resource,
            resource_id=project_id,
            target_customer=str(row["customer_external_id"]),
            target_group=auth.target_group,
            member_groups=auth.member_groups,
            extra_context=auth.extra_context,
            vp_client=deps.get_vp_client(),
            provider=provider,
        )
    except TmfApiError as exc:
        if exc.kind is TmfErrorKind.AUTHORIZATION:
            _deny_claim(provider, caller=caller, row=row, project_id=project_id)
        raise
    return auth


def _authorize_assignment(
    provider: Any,
    *,
    operation: str,
    caller: str,
    row: dict[str, Any],
    project_id: str,
    target_owner: str | None,
    target_group_id: str | None,
) -> assignment_domain.AssignmentAuthorization:
    """Envelope step 4 for assign/transfer: the row-derived decision (D4).

    ``targetGroupId`` → ``GroupTarget``; a person target on an unassigned row →
    ``UnassignedQueue``; on a person-owned row → ``ProjectRecord`` with
    ``targetOwner = owner_user_id``; on a group-owned row → ``GroupQueue`` with
    ``targetGroup = owner_group_id``, the caller's ``memberGroups``/
    ``administeredGroups`` and the target's ``targetUserGroups`` (all sets
    present even when empty, no ``targetOwner``). A Cedar deny is a 403 with the
    message selected by ``_denial_message``.
    """
    auth = assignment_domain.assignment_authorization(
        provider,
        caller=caller,
        row=row,
        target_owner=target_owner,
        target_group_id=target_group_id,
    )
    try:
        authorize(
            action=_ASSIGNMENT_ACTION,
            resource=auth.resource,
            resource_id=project_id,
            target_customer=str(row["customer_external_id"]),
            target_group=auth.target_group,
            member_groups=auth.member_groups,
            group_authority_scope=auth.administered_groups,
            target_user_groups=auth.target_user_groups,
            extra_context=auth.extra_context,
            vp_client=deps.get_vp_client(),
            provider=provider,
        )
    except TmfApiError as exc:
        if exc.kind is TmfErrorKind.AUTHORIZATION:
            _deny_assignment(
                provider,
                operation=operation,
                caller=caller,
                row=row,
                project_id=project_id,
                target_owner=target_owner,
                target_group_id=target_group_id,
                administered_groups=auth.administered_groups,
                target_user_groups=auth.target_user_groups,
            )
        raise
    return auth


def _closed_guard(row: dict[str, Any]) -> None:
    """Envelope step 5: the uniform closed-project precondition (409 after
    Cedar — an unauthorized caller never reaches a guard's named state)."""
    assignment_domain.ensure_project_open(row)


def _project_resource(row: dict[str, Any]) -> dict[str, Any]:
    return events.project_to_resource(
        row,
        BASE_PATH,
        owner_display_name=row.get("owner_display_name"),
        owner_group_name=row.get("owner_group_name"),
    )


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


def _parse_assignment_command(request: TmfRequest) -> tuple[str | None, str | None]:
    """Envelope step 3 for assign/transfer: the closed body and the
    exactly-one-target rule (``targetOwner`` xor ``targetGroupId``; a non-UUID
    ``targetGroupId`` is a 400 naming the field)."""
    if request.json is None:
        raise domain.invalid_input("a command body is required")
    try:
        body = ProjectAssignmentCommand.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    target_owner = body.targetOwner
    target_group_id = body.targetGroupId
    if (target_owner is None) == (target_group_id is None):
        raise domain.invalid_input(
            "Exactly one of targetOwner or targetGroupId is required"
        )
    if target_owner is not None and not target_owner.strip():
        raise domain.invalid_input("targetOwner must not be empty")
    if target_group_id is not None:
        if not target_group_id.strip():
            raise domain.invalid_input("targetGroupId must not be empty")
        try:
            uuid.UUID(target_group_id)
        except ValueError:
            raise domain.invalid_input("targetGroupId must be a UUID") from None
    return target_owner, target_group_id


def _run_assignment(
    request: TmfRequest,
    *,
    mode: str,
    parse_target: bool,
) -> TmfResponse:
    """The shared claim/assign/transfer envelope. ``mode`` is ``claim``,
    ``assign`` or ``transfer``; ``parse_target`` is False for claim (no body —
    the caller claims for themselves)."""
    raw_project_id = path_id(request, "customerProject")
    try:
        project_id = str(uuid_or_404(raw_project_id))
        caller = _actor()
        target_owner: str | None = None
        target_group_id: str | None = None
        if parse_target:
            target_owner, target_group_id = _parse_assignment_command(request)
        else:
            target_owner = caller

        row = _load_project(project_id)
        provider = deps.get_provider()
        if mode == "claim":
            claim_auth = _authorize_claim(
                provider, caller=caller, row=row, project_id=project_id
            )
            _closed_guard(row)
            # Envelope step 8: the caller is the claim target — active PM
            # covering the project's customer (direct ∪ group), after Cedar.
            assignment_domain.validate_assignment_target(
                provider,
                user_id=caller,
                customer_external_id=str(row["customer_external_id"]),
            )
            updated, outbox = assignment_domain.claim_project(
                provider,
                project_id=project_id,
                actor=caller,
                member_group_ids=claim_auth.member_group_ids,
            )
        else:
            _authorize_assignment(
                provider,
                operation=mode,
                caller=caller,
                row=row,
                project_id=project_id,
                target_owner=target_owner,
                target_group_id=target_group_id,
            )
            _closed_guard(row)
            if target_group_id is None:
                assert target_owner is not None  # validated at the boundary
                # Envelope step 8: the target must be an active project manager
                # covering the project's customer (a group target needs no
                # coverage/eligibility test).
                assignment_domain.validate_assignment_target(
                    provider,
                    user_id=target_owner,
                    customer_external_id=str(row["customer_external_id"]),
                )
            command = (
                assignment_domain.assign_project
                if mode == "assign"
                else assignment_domain.transfer_project
            )
            updated, outbox = command(
                provider,
                project_id=project_id,
                actor=caller,
                target_owner=target_owner,
                target_group_id=target_group_id,
                previous_owner_user_id=row.get("owner_user_id"),
                previous_owner_group_id=row.get("owner_group_id"),
            )
        events.publish_rows(outbox, provider=provider)
    except TmfApiError as exc:
        _record_command_refusal(mode, project_id=raw_project_id, exc=exc)
        raise
    _record_command_metric(mode, "success")
    return TmfResponse(200, _project_resource(updated))


def claim_customer_project(request: TmfRequest) -> TmfResponse:
    """``POST /customerProject/{id}/claim`` — claim for the caller (a member may
    claim a project waiting in their group's queue)."""
    return _run_assignment(request, mode="claim", parse_target=False)


def assign_customer_project(request: TmfRequest) -> TmfResponse:
    """``POST /customerProject/{id}/assign`` — assign to ``targetOwner`` (a
    person) or ``targetGroupId`` (a user group)."""
    return _run_assignment(request, mode="assign", parse_target=True)


def transfer_customer_project(request: TmfRequest) -> TmfResponse:
    """``POST /customerProject/{id}/transfer`` — transfer to ``targetOwner`` or
    ``targetGroupId``."""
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


def _id_text(value: Any) -> str | None:
    """Render a database id as a string (psycopg returns uuid.UUID for the
    uuid columns — the rule's target_group_id and id — and the resource JSON
    must carry strings; D-1)."""
    return str(value) if value is not None else None


def _rule_resource(row: dict[str, Any]) -> dict[str, Any]:
    resource_id = str(row["id"])
    return {
        "id": resource_id,
        "href": f"{BASE_PATH}/projectAssignmentRule/{resource_id}",
        "@type": "ProjectAssignmentRule",
        "priority": row["priority"],
        "customerExternalId": row["customer_external_id"],
        # Contract ProjectAssignmentRule 1.6.0: exactly one of targetUserId or
        # targetGroupId is set; the other is null. The uuid column ids are
        # rendered as strings (D-1).
        "targetUserId": _id_text(row.get("target_user_id")),
        "targetGroupId": _id_text(row.get("target_group_id")),
        "active": row["active"],
    }


def _validate_rule_group_id(target_group_id: str) -> None:
    if not target_group_id.strip():
        raise domain.invalid_input("targetGroupId must not be empty")
    try:
        uuid.UUID(target_group_id)
    except ValueError:
        raise domain.invalid_input("targetGroupId must be a UUID") from None


def _authorize_rule_values(
    customer: str,
    *,
    target_user_id: str | None = None,
    target_group_id: str | None = None,
    rule_id: str | None = None,
) -> None:
    """The TM-3 scoping decision for a rule carrying ``customer`` and exactly
    one target.

    A **person target** passes ``extra_context={"targetUserId": target}``
    (delivered, byte-identical); a **group target** passes the dedicated
    ``target_group=`` keyword parameter and no ``targetUserId`` (the delivered
    permit's ``context has targetUserId`` guard then refuses a program manager
    with 403; an admin rides ``adminFullAccess``)."""
    assignment_domain.authorize_rule_scope(
        deps.get_provider(),
        customer=customer,
        target_user_id=target_user_id,
        target_group_id=target_group_id,
        rule_id=rule_id,
        vp_client=deps.get_vp_client(),
    )


def _authorize_rule(rule_row: dict[str, Any]) -> None:
    """The TM-3 scoping decision for an existing rule row (update/delete)."""
    _authorize_rule_values(
        str(rule_row["customer_external_id"]),
        target_user_id=_id_text(rule_row.get("target_user_id")),
        target_group_id=_id_text(rule_row.get("target_group_id")),
        rule_id=_id_text(rule_row["id"]),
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
    if not body.customerExternalId.strip():
        raise domain.invalid_input("customerExternalId must not be empty")
    target_user_id, target_group_id = assignment_domain.validate_rule_target_pair(
        body.targetUserId, body.targetGroupId
    )
    if target_group_id is not None:
        _validate_rule_group_id(target_group_id)
    _authorize_rule_values(
        body.customerExternalId,
        target_user_id=target_user_id,
        target_group_id=target_group_id,
    )
    try:
        row = assignment_domain.create_rule(
            deps.get_provider(),
            priority=body.priority,
            customer_external_id=body.customerExternalId,
            target_user_id=target_user_id,
            target_group_id=target_group_id,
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
    audited (TM-5). The **resulting** target pair must carry exactly one of
    ``targetUserId`` or ``targetGroupId``."""
    rule_id = str(uuid_or_404(path_id(request, "projectAssignmentRule")))
    if request.json is None:
        raise domain.invalid_input("a merge-patch body is required")
    existing = assignment_domain.get_rule(deps.get_provider(), rule_id)
    if existing is None:
        raise domain.not_found("project assignment rule", rule_id)
    _authorize_rule(existing)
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
    merged_active: bool = (
        body.active if body.active is not None else bool(existing["active"])
    )
    # CR-1 / TM-3: validate the **resulting** target pair (exactly one) and the
    # non-empty customer (contract minLength 1), then authorize the resulting
    # rule values — not only the pre-patch row — so a PGM cannot retarget an
    # in-scope rule to an out-of-scope customer/unsupervised PM or a group.
    merged_user_id, merged_group_id = assignment_domain.merge_rule_target(
        existing, request.json
    )
    if merged_group_id is not None:
        _validate_rule_group_id(merged_group_id)
    if not merged_customer.strip():
        raise domain.invalid_input("customerExternalId must not be empty")
    _authorize_rule_values(
        merged_customer,
        target_user_id=merged_user_id,
        target_group_id=merged_group_id,
        rule_id=rule_id,
    )
    try:
        row = assignment_domain.update_rule(
            deps.get_provider(),
            rule_id=rule_id,
            priority=merged_priority,
            customer_external_id=merged_customer,
            target_user_id=merged_user_id,
            target_group_id=merged_group_id,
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
    _authorize_rule(existing)
    assignment_domain.delete_rule(deps.get_provider(), rule_id=rule_id)
    return TmfResponse(204, None)


# --------------------------------------------------------------------------
# The group-queue read (D5 — GET /groupQueue)
# --------------------------------------------------------------------------


def _parse_group_queue_filter(request: TmfRequest) -> str | None:
    """The optional ``groupId`` filter (contract ``GroupQueueIdFilter`` — a
    UUID when present): a present-but-empty or malformed value is a 400
    ``InvalidInput`` naming the field."""
    raw = request.query.get("groupId")
    if raw is None:
        return None
    if not raw:
        raise domain.invalid_input("groupId must be a UUID")
    try:
        return str(uuid.UUID(raw))
    except ValueError:
        raise domain.invalid_input("groupId must be a UUID") from None


def list_group_queue(request: TmfRequest) -> TmfResponse:
    """``GET /groupQueue`` — the group queue page (FIFO, summary entries).

    Authorized by ``readProjectData`` on ``GroupQueue``: a member or
    administrator of the named group (``groupId``), or a caller with at least
    one membership/administration for the collection form; a platform admin
    reads every group and naming an unknown group yields an empty page. An
    outsider is 403 with no entries disclosed; the queue read grants no project
    access. ``fields=`` validates against ``GroupQueueEntryFields``.
    """
    offset, limit = parse_paging(request)
    fields = parse_fields(request, domain.GROUP_QUEUE_ENTRY_FIELDS)
    group_id = _parse_group_queue_filter(request)
    caller = current_caller()
    if caller is None:
        raise TmfApiError(
            TmfErrorKind.AUTHENTICATION,
            reason="MissingToken",
            message="An authenticated principal is required",
        )
    subject = caller.subject
    provider = deps.get_provider()
    scope = assignment_domain.group_read_authorization(
        provider, caller=subject, target_group=group_id
    )
    try:
        authorize(
            action=_READ_ACTION,
            resource=_GROUP_QUEUE,
            resource_id=group_id,
            target_group=group_id,
            group_authority_scope=scope.administered_groups,
            member_groups=scope.member_groups,
            vp_client=deps.get_vp_client(),
            provider=provider,
        )
    except TmfApiError as exc:
        if exc.kind is TmfErrorKind.AUTHORIZATION:
            raise domain.forbidden(
                _denial_message(
                    operation="groupQueue",
                    caller=subject,
                    named_group=group_id,
                )
            ) from None
        raise
    is_admin = "admin" in caller.roles
    # Reuse the scope already resolved for Cedar (one group read per request):
    # the unnamed collection row filter is the caller's member ∪ administered
    # groups, every group for a platform admin.
    group_ids: list[str] | None = None
    if group_id is None and not is_admin:
        group_ids = list(
            dict.fromkeys([*scope.member_groups, *scope.administered_groups])
        )
    total, rows = assignment_domain.list_group_queue(
        provider,
        offset=offset,
        limit=limit,
        group_id=group_id,
        group_ids=group_ids,
        caller=subject,
        admin=is_admin,
    )
    items = [
        domain.group_queue_entry_to_resource(
            row, BASE_PATH, owner_group_name=row.get("owner_group_name")
        )
        for row in rows
    ]
    items = apply_fields(items, fields, domain.GROUP_QUEUE_ENTRY_REQUIRED)
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


# --------------------------------------------------------------------------
# The eligible-target read (D6 — GET /assignmentTarget)
# --------------------------------------------------------------------------


def _parse_assignment_target_query(
    request: TmfRequest,
) -> tuple[str, str | None, str, str | None]:
    """Boundary validation for ``GET /assignmentTarget``: the closed query
    model, the one-of scope rule (``customerProjectId`` xor ``projectTaskId``),
    ``kind=group`` only for a customer project and ``search`` trimmed to 1–100
    characters."""
    raw: dict[str, Any] = {}
    for key in ("customerProjectId", "projectTaskId", "kind", "search"):
        if key in request.query:
            raw[key] = request.query[key]
    try:
        query = AssignmentTargetQuery.model_validate(raw)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    if query.customerProjectId == "":
        raise domain.invalid_input("customerProjectId must not be empty")
    if query.projectTaskId == "":
        raise domain.invalid_input("projectTaskId must not be empty")
    if (query.customerProjectId is None) == (query.projectTaskId is None):
        raise domain.invalid_input(
            "Exactly one of customerProjectId or projectTaskId is required"
        )
    if query.kind == "group" and query.projectTaskId is not None:
        raise domain.invalid_input("kind=group is only offered for a customer project")
    search: str | None = None
    if query.search is not None:
        trimmed = query.search.strip()
        if not 1 <= len(trimmed) <= 100:
            raise domain.invalid_input("search must be between 1 and 100 characters")
        search = trimmed
    assert query.customerProjectId is not None or query.projectTaskId is not None
    return (
        query.customerProjectId or query.projectTaskId or "",
        query.projectTaskId,
        query.kind,
        search,
    )


def _load_target_project(customer_project_id: str) -> dict[str, Any]:
    """Load the project named by ``customerProjectId`` (404 if absent — a
    malformed id addresses nothing)."""
    try:
        project_id = str(uuid.UUID(customer_project_id))
    except ValueError:
        raise domain.not_found("customer project", customer_project_id) from None
    row = db.transaction(
        lambda conn: repository.get_project_by_id(conn, project_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise domain.not_found("customer project", customer_project_id)
    return row


def _load_target_task(project_task_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load the task and its project named by ``projectTaskId`` (404 if either
    is absent)."""
    try:
        task_id = str(uuid.UUID(project_task_id))
    except ValueError:
        raise domain.not_found("project task", project_task_id) from None

    def work(conn: Any) -> tuple[dict[str, Any], dict[str, Any]] | None:
        task = repository.get_task_by_id(conn, task_id)
        if task is None:
            return None
        project = repository.get_project_by_id(conn, str(task["customer_project_id"]))
        if project is None:
            return None
        return task, project

    result = db.transaction(work, provider=deps.get_provider())
    if result is None:
        raise domain.not_found("project task", project_task_id)
    return result


def _authorize_assignment_target(
    provider: Any,
    *,
    caller: str,
    kind: str,
    project_id: str,
    task_id: str | None,
    customer_external_id: str,
    owner_group_id: str | None,
    owner_user_id: str | None,
) -> None:
    """One row-derived decision for the eligible-target read (design › D6,
    Handlers): the admin-only group list decides on ``GroupTarget``; a task
    decides on the delivered task-transfer ``ProjectRecord`` (the project owner
    omitted when the project is group-owned or unassigned); a group-owned
    project decides on ``readAssignmentTarget`` on ``AssignmentTarget`` with
    ``targetGroup = owner_group_id`` and the caller's administered groups
    (the owning group's administrator, or a platform admin); a person-owned
    project on the delivered ``ProjectRecord``; an unassigned project on the
    delivered ``UnassignedQueue``."""
    try:
        if kind == "group":
            authorize(
                action=_ASSIGNMENT_ACTION,
                resource=_GROUP_TARGET,
                resource_id=project_id,
                target_customer=customer_external_id,
                vp_client=deps.get_vp_client(),
                provider=provider,
            )
        elif task_id is not None:
            extra: dict[str, Any] = {}
            if owner_user_id is not None:
                extra["targetOwner"] = owner_user_id
            authorize(
                action=_ASSIGNMENT_ACTION,
                resource=_PROJECT_RECORD,
                resource_id=project_id,
                target_customer=customer_external_id,
                extra_context=extra,
                vp_client=deps.get_vp_client(),
                provider=provider,
            )
        elif owner_group_id is not None:
            scope = assignment_domain.group_read_authorization(
                provider, caller=caller, target_group=owner_group_id
            )
            authorize(
                action=_READ_TARGET_ACTION,
                resource=_ASSIGNMENT_TARGET,
                resource_id=project_id,
                target_customer=customer_external_id,
                target_group=owner_group_id,
                group_authority_scope=scope.administered_groups,
                member_groups=scope.member_groups,
                vp_client=deps.get_vp_client(),
                provider=provider,
            )
        elif owner_user_id is not None:
            authorize(
                action=_ASSIGNMENT_ACTION,
                resource=_PROJECT_RECORD,
                resource_id=project_id,
                target_customer=customer_external_id,
                extra_context={"targetOwner": owner_user_id},
                vp_client=deps.get_vp_client(),
                provider=provider,
            )
        else:
            authorize(
                action=_ASSIGNMENT_ACTION,
                resource=_UNASSIGNED_QUEUE,
                resource_id=project_id,
                target_customer=customer_external_id,
                vp_client=deps.get_vp_client(),
                provider=provider,
            )
    except TmfApiError as exc:
        if exc.kind is TmfErrorKind.AUTHORIZATION:
            raise domain.forbidden(
                _denial_message(
                    operation="assignmentTarget",
                    caller=caller,
                    project_id=None if task_id is not None else project_id,
                    task_id=task_id,
                )
            ) from None
        raise


def list_assignment_target(request: TmfRequest) -> TmfResponse:
    """``GET /assignmentTarget`` — eligible assignment targets for a project or
    a task, computed at request time from the identity directory mirror.

    Only eligible entries are returned (active project managers covering the
    project's customer — for a group admin of the owning group only that
    group's eligible members; active users other than the current owner for a
    task; every user group for a platform admin). The list discloses no role
    assignments and no direct customer assignments; a caller who may not assign
    or transfer the project/task is refused 403 with no data, an unknown scope
    is 404 and a directory failure is 503. Supports paging and ``fields=``.
    """
    offset, limit = parse_paging(request)
    fields = parse_fields(request, domain.ASSIGNMENT_TARGET_FIELDS)
    scope_id, project_task_id, kind, search = _parse_assignment_target_query(request)
    caller = current_caller()
    if caller is None:
        raise TmfApiError(
            TmfErrorKind.AUTHENTICATION,
            reason="MissingToken",
            message="An authenticated principal is required",
        )
    subject = caller.subject
    is_admin = "admin" in caller.roles
    provider = deps.get_provider()
    task_owner_user_id: str | None = None
    if project_task_id is not None:
        task, project = _load_target_task(scope_id)
        task_id: str | None = str(task["id"])
        project_id = str(project["id"])
        task_owner_user_id = task.get("owner")
        is_task = True
    else:
        project = _load_target_project(scope_id)
        task_id = None
        project_id = str(project["id"])
        is_task = False
    owner_group_id = project.get("owner_group_id")
    owner_user_id = project.get("owner_user_id")
    customer_external_id = str(project["customer_external_id"])
    _authorize_assignment_target(
        provider,
        caller=subject,
        kind=kind,
        project_id=project_id,
        task_id=task_id,
        customer_external_id=customer_external_id,
        owner_group_id=(str(owner_group_id) if owner_group_id is not None else None),
        owner_user_id=(str(owner_user_id) if owner_user_id is not None else None),
    )
    # The owning group's administrator sees only the eligible members of that
    # group; a platform admin sees every eligible person.
    group_filter_id: str | None = None
    if kind == "person" and not is_task and owner_group_id is not None and not is_admin:
        group_filter_id = str(owner_group_id)
    total, entries = assignment_domain.list_eligible_targets(
        provider,
        offset=offset,
        limit=limit,
        kind=kind,
        customer_external_id=(None if is_task else customer_external_id),
        task_owner_user_id=task_owner_user_id,
        task=is_task,
        group_filter_id=group_filter_id,
        search=search,
        is_admin=is_admin,
    )
    items = apply_fields(entries, fields, domain.ASSIGNMENT_TARGET_REQUIRED)
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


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
list_group_queue_handler = tmf_handler(
    list_group_queue, handler_name="groupQueue.list", auth=auth_config()
)
list_assignment_target_handler = tmf_handler(
    list_assignment_target, handler_name="assignmentTarget.list", auth=auth_config()
)
