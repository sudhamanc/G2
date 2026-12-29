"""The create/patch handlers for the three managed resources (design §4 —
task 4.3).

- ``POST /customerProject`` — the manual project (closed payload
  ``{customerExternalId, name, description}``; ``source='manual'`` — orders
  never auto-join it, D2);
- ``PATCH /customerProject/{id}`` — ``application/merge-patch+json``,
  patchable ``name``/``description``/``state`` only;
- ``POST``/``PATCH /raItem`` and ``POST``/``PATCH /projectTask`` — the
  PM-managed RAID/task resources.

All six commands are wrapped in the delivered ``IdempotencyGateway`` with
``IdempotencySpec(required=True)`` (missing key → 400 ``MissingIdempotencyKey``;
a replay returns the original status+body; a failed command does not consume
its key).

Authorization (design §5): every write makes a **per-item** ``manageProjectData``
decision (``resource=ProjectRecord``, ``target_customer=<the project's
customer>`` — for a create, the payload's customer). Deny → 403 + ``denied``
audit entry, **nothing written**; VP unavailable → 503 fail closed (T1/T2).

The status patches validate the state machine **inside the transaction**
(guarded ``UPDATE … WHERE status = %s``, T10) and append the server-side
``transitions`` entry ``{from, to, at, by}`` built from the authenticated
principal — never accepted from the payload. The outbox event row is written
in the **same transaction** as the change and **nothing publishes for a
rejected change** (the 400/403/409 paths raise before the transaction, or the
transaction rolls back — no event).

add-pm-assignment-and-checklists (task 4.10): a closed project rejects every
mutation with 409 ``ProjectClosed`` (the uniform ``ensure_project_open``
precondition after Cedar), and ``PATCH customerProject`` setting
``state = "closed"`` runs the closure gate **inside the close transaction** in
the pinned order — no closure checklist → 409 ``NoClosureChecklist``; open
mandatory closure items → 409 ``OpenMandatoryClosureItems`` + ``openItems[]``;
no captured customer-acceptance record → 409 ``MissingCustomerAcceptance``.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime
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
from galaxy_common.audit import ActorType
from galaxy_common.auth import current_caller
from galaxy_common.observability import get_correlation
from galaxy_common.policy import authorize
from pydantic import BaseModel, ConfigDict, ValidationError

from project_management import audit, deps, domain, events, reads, repository
from project_management.config import BASE_PATH, auth_config
from project_management.domain import assignment as assignment_domain
from project_management.domain import checklists as checklists_domain
from project_management.domain import workspace as workspace_domain

__all__ = [
    "CustomerProjectCreate",
    "CustomerProjectPatch",
    "ProjectTaskCreate",
    "ProjectTaskPatch",
    "RaItemCreate",
    "RaItemPatch",
    "create_customer_project",
    "create_customer_project_handler",
    "create_project_task",
    "create_project_task_handler",
    "create_ra_item",
    "create_ra_item_handler",
    "patch_customer_project",
    "patch_customer_project_handler",
    "patch_project_task",
    "patch_project_task_handler",
    "patch_ra_item",
    "patch_ra_item_handler",
]

_MANAGE_ACTION = "manageProjectData"
_PROJECT_RECORD = "ProjectRecord"

_logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------
# Boundary models (closed — T3; an unknown key is a 400)
# --------------------------------------------------------------------------


class CustomerProjectCreate(BaseModel):
    """The create payload (closed — contract › CustomerProjectCreate).

    add-pm-assignment-and-checklists: the optional ``handoffTemplateId`` /
    ``closureTemplateId`` select the checklist templates instantiated with the
    project (the manual path); omission selects the default active template of
    each kind (design › Data model › Templates)."""

    model_config = ConfigDict(extra="forbid")

    customerExternalId: str
    name: str
    description: str | None = None
    handoffTemplateId: str | None = None
    closureTemplateId: str | None = None


class CustomerProjectPatch(BaseModel):
    """The patch payload (closed — contract › CustomerProjectPatch; the
    patchable set is pinned: ``name``/``description``/``state``)."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    description: str | None = None
    state: str | None = None


class RaItemCreate(BaseModel):
    """The RAID create payload (closed — contract › RaItemCreate)."""

    model_config = ConfigDict(extra="forbid")

    customerProjectId: str
    siteId: str | None = None
    raType: str
    title: str
    description: str | None = None
    owner: str
    dueDate: str | None = None
    status: str | None = None


class RaItemPatch(BaseModel):
    """The RAID patch payload (closed — contract › RaItemPatch; the patchable
    set is pinned: ``title``/``description``/``owner``/``dueDate``/``status``)."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    description: str | None = None
    owner: str | None = None
    dueDate: str | None = None
    status: str | None = None


class ProjectTaskCreate(BaseModel):
    """The task create payload (closed — contract › ProjectTaskCreate).

    ``owner`` is optional and nullable (contract: ``type: [string, "null"]``):
    when absent/null the task defaults to the project's current project
    manager (an unassigned project yields an owner-less task — m-2758)."""

    model_config = ConfigDict(extra="forbid")

    customerProjectId: str
    siteId: str | None = None
    title: str
    description: str | None = None
    owner: str | None = None
    dueDate: str | None = None
    status: str | None = None


class ProjectTaskPatch(BaseModel):
    """The task patch payload (closed — contract › ProjectTaskPatch)."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    description: str | None = None
    owner: str | None = None
    dueDate: str | None = None
    status: str | None = None


def _validation_error(exc: ValidationError) -> TmfApiError:
    errors = exc.errors()
    first: Any = errors[0] if errors else {}
    location = ".".join(str(part) for part in first.get("loc", ()))
    return domain.invalid_input(
        f"{location or 'body'}: {first.get('msg', 'invalid request')}"
    )


def _actor() -> str:
    """The authenticated principal (the ``transitions`` ``by`` — T10: built
    server-side, never accepted from the payload).

    Fail closed (S-2): a missing principal is a 401, never a silent
    ``"anonymous"`` — the audit trail must never attribute a write to nobody."""
    caller = current_caller()
    if caller is None:
        raise TmfApiError(
            TmfErrorKind.AUTHENTICATION,
            reason="MissingToken",
            message="An authenticated principal is required",
        )
    return caller.subject


def _audit_actor() -> tuple[str, ActorType]:
    """The audit actor of a PM command — the **verified** caller (the same
    principal :func:`_actor` names; fail closed, never ``"anonymous"`` —
    design D8, threat-model T-5)."""
    return audit.actor_for(current_caller())


def _correlation_id() -> str:
    """The request's correlation id (end-to-end trace, AGENTS.md §8.5)."""
    correlation = get_correlation()
    return correlation.correlation_id if correlation else ""


def _audit_iso(value: Any) -> Any:
    """A JSON-safe rendering for an audit value map: a ``datetime`` (the
    timestamptz read shape) becomes its ISO string; anything else passes
    through. The audit writer ``json.dumps`` the maps, so a raw datetime would
    fail the insert."""
    if isinstance(value, datetime):
        return value.isoformat()
    return value


#: Merge-patch fields that may be explicitly nulled (the contract's
#: ``type: [string, "null"]`` — an explicit null **clears** the value). Every
#: other patchable field is non-nullable, so an explicit null is a 400
#: (RC-1 — merge-patch semantics must not conflate "absent" with "null").
_CLEARABLE_PATCH_FIELDS = frozenset({"dueDate"})

#: The ``projectTask`` clearable set adds ``owner`` (contract ›
#: ProjectTaskPatch.owner: ``null`` returns the task to the open pool — m-2758).
_TASK_CLEARABLE_PATCH_FIELDS = frozenset({"dueDate", "owner"})


def _reject_null_patch_fields(
    body: BaseModel, *, clearable: frozenset[str] = frozenset()
) -> None:
    """400 on an explicit ``null`` for a non-nullable patch field (RC-1).

    ``model_fields_set`` distinguishes "key absent" (keep the current value)
    from "key present" (apply it — or, for a clearable field like
    ``dueDate``, an explicit null clears)."""
    for field in body.model_fields_set:
        if getattr(body, field) is None and field not in clearable:
            raise domain.invalid_input(f"{field} must not be null")


def _parse_due_date(value: str | None, field: str) -> datetime | None:
    if value is None:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise domain.invalid_input(f"{field} must be an ISO date-time") from None


def _authorize_write(item_id: str, target_customer: str) -> None:
    """The per-item ``manageProjectData`` decision (deny → 403 + audit,
    nothing written; VP unavailable → 503 fail closed — T1/T2)."""
    authorize(
        action=_MANAGE_ACTION,
        resource=_PROJECT_RECORD,
        resource_id=item_id,
        target_customer=target_customer,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _refresh_project_row(project_id: str) -> dict[str, Any] | None:
    """Re-read the committed project row after the post-commit rule evaluation
    (D3, DEF-PM-05).

    The rule evaluation commits its conditional assignment in a **second**
    transaction, so the creation transaction's row predates the rule-assigned
    ``owner_user_id``. Fail-safe (D3): a failure of this refresh read returns
    ``None`` — the caller falls back to the creation row — so an
    already-committed creation is never failed by the response refresh."""
    try:
        return db.transaction(
            lambda conn: repository.get_project_by_id(conn, project_id),
            provider=deps.get_provider(),
        )
    except Exception as exc:  # noqa: BLE001 — refresh failure must not fail creation
        _logger.warning(
            "project refresh after rule evaluation failed; returning the creation row",
            extra={"project_id": project_id, "error_type": type(exc).__name__},
        )
        return None


def _item_project(project_id: str) -> dict[str, Any]:
    """The project row of an existing RAID/task item (one parameterized read)
    — the per-item decision target's customer and the closed-project guard
    input."""
    project = db.transaction(
        lambda conn: repository.get_project_by_id(conn, project_id),
        provider=deps.get_provider(),
    )
    if project is None:
        # The item's project vanished between the two reads — an internal
        # inconsistency, contained as a 500 (never a silent allow).
        raise RuntimeError(f"project {project_id} vanished for an existing item")
    return project


# --------------------------------------------------------------------------
# customerProject create/patch
# --------------------------------------------------------------------------


def create_customer_project(request: TmfRequest) -> TmfResponse:
    """``POST /tmf-api/projectManagement/v5/customerProject`` (manual)."""
    if request.json is None:
        raise domain.invalid_input("a customerProject body is required")
    try:
        body = CustomerProjectCreate.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    if not body.customerExternalId.strip():
        raise domain.invalid_input("customerExternalId must not be empty")
    if not body.name.strip():
        raise domain.invalid_input("name must not be empty")

    project_id = str(uuid.uuid4())
    # Per-item decision on the payload's customer (T1/T2).
    _authorize_write(project_id, body.customerExternalId)

    def work(conn: Any) -> tuple[dict[str, Any], list[Any]]:
        row = repository.insert_manual_project(
            conn,
            project_id=project_id,
            customer_external_id=body.customerExternalId,
            name=body.name,
            description=body.description,
        )
        # add-pm-assignment-and-checklists (task 8.1): instantiate the handoff +
        # closure checklists **in the creation transaction** (explicit template
        # selection on the manual path; omission selects the default).
        checklists_domain.instantiate_checklists(
            conn,
            project_id=project_id,
            handoff_template_id=body.handoffTemplateId,
            closure_template_id=body.closureTemplateId,
        )
        # Creation publishes exactly one CustomerProjectCreateEvent (the
        # manual path — contract › CustomerProjectCreateEvent), in the same
        # transaction (no order tie → no orderid extension).
        outbox = events.write_project_create_event(
            conn, row=row, base_path=BASE_PATH, order_id=None
        )
        return row, [outbox]

    row, outbox_rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(outbox_rows, provider=deps.get_provider())
    # add-pm-assignment-and-checklists (task 8.1, D3): AFTER the creation
    # transaction commits, the fail-safe rule evaluation runs — any failure
    # leaves the project unassigned and never blocks creation.
    assignment_domain.apply_assignment_rules(
        deps.get_provider(),
        project_id=project_id,
        customer_external_id=body.customerExternalId,
        order_id=None,
    )
    # DEF-PM-05 (D3): the rule evaluation may have assigned the owner in its
    # own (second) transaction after the creation committed — build the 201
    # from the refreshed committed row so the response reflects the
    # rule-assigned owner (fail-safe: a refresh failure falls back to `row`).
    refreshed = _refresh_project_row(project_id)
    resource = events.project_to_resource(refreshed or row, BASE_PATH)
    return TmfResponse(
        201, resource, headers={"Location": f"{BASE_PATH}/customerProject/{project_id}"}
    )


def patch_customer_project(request: TmfRequest) -> TmfResponse:
    """``PATCH /tmf-api/projectManagement/v5/customerProject/{id}``
    (``application/merge-patch+json``; patchable ``name``/``description``/
    ``state`` only — T3)."""
    project_id = str(reads.uuid_or_404(reads.path_id(request, "customerProject")))
    if request.json is None:
        raise domain.invalid_input("a merge-patch body is required")
    # The non-patchable-key check names the offender deterministically (T3).
    domain.validate_patch_keys(request.json, domain.CUSTOMER_PROJECT_PATCHABLE)
    try:
        body = CustomerProjectPatch.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    # RC-1: an explicit null on a non-nullable patchable field is a 400
    # (name/description/state are non-nullable in the contract).
    _reject_null_patch_fields(body)
    if body.state is not None and body.state not in ("active", "closed"):
        raise domain.invalid_input("state must be one of active, closed")

    row = db.transaction(
        lambda conn: repository.get_project_by_id(conn, project_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise domain.not_found("customer project", project_id)
    _authorize_write(project_id, str(row["customer_external_id"]))
    # add-pm-assignment-and-checklists (4.10, D6): the uniform closed-project
    # precondition (after Cedar — an unauthorized caller never reaches the
    # guard's named state); a closed project rejects every mutation.
    assignment_domain.ensure_project_open(row)

    def work(conn: Any) -> tuple[dict[str, Any], list[Any]]:
        current = repository.get_project_by_id(conn, project_id)
        if current is None:  # pragma: no cover — loaded above
            raise domain.not_found("customer project", project_id)
        assignment_domain.ensure_project_open(current)
        # The closure gate (revised spec, D6) runs inside the close
        # transaction in the pinned order: no closure checklist → 409
        # NoClosureChecklist; open mandatory closure items → 409
        # OpenMandatoryClosureItems + openItems[]; no captured acceptance
        # record → 409 MissingCustomerAcceptance. A refusal raises inside the
        # transaction (rolls back to active) and publishes nothing.
        if body.state == "closed":
            checklists_domain.ensure_closure_gate(conn, project_id=project_id)
        updated = repository.update_project(
            conn,
            project_id=project_id,
            name=body.name if body.name is not None else str(current["name"]),
            description=(
                body.description
                if body.description is not None
                else current.get("description")
            ),
            state=body.state if body.state is not None else str(current["state"]),
        )
        outbox: list[Any] = []
        if body.state is not None and body.state != current["state"]:
            # A state change publishes exactly one
            # CustomerProjectStateChangeEvent (same transaction).
            outbox.append(events.write_project_state_change_event(conn, row=updated))
        return updated, outbox

    updated, outbox_rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(outbox_rows, provider=deps.get_provider())
    return TmfResponse(200, events.project_to_resource(updated, BASE_PATH))


# --------------------------------------------------------------------------
# raItem create/patch
# --------------------------------------------------------------------------


def _load_project_and_site(
    conn: Any, *, project_id: str, site_id: str | None
) -> dict[str, Any]:
    """The create-path existence checks: the project (404) and — when given —
    the site (404; it must belong to the project, else 400)."""
    project = repository.get_project_by_id(conn, project_id)
    if project is None:
        raise domain.not_found("customer project", project_id)
    if site_id is not None:
        site = repository.get_site_by_id(conn, site_id)
        if site is None:
            raise domain.not_found("project site", site_id)
        if str(site["customer_project_id"]) != project_id:
            raise domain.invalid_input("siteId does not belong to the customer project")
    return project


def create_ra_item(request: TmfRequest) -> TmfResponse:
    """``POST /tmf-api/projectManagement/v5/raItem``."""
    if request.json is None:
        raise domain.invalid_input("an raItem body is required")
    try:
        body = RaItemCreate.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    if body.raType not in domain.RA_TYPES:
        raise domain.invalid_input(
            f"raType must be one of {', '.join(domain.RA_TYPES)}"
        )
    if not body.title.strip():
        raise domain.invalid_input("title must not be empty")
    if not body.owner.strip():
        raise domain.invalid_input("owner must not be empty")
    # A create starts at ``open`` — any other status would bypass the state
    # machine (T10).
    if body.status is not None and body.status != "open":
        raise domain.invalid_input("a new raItem must start at status 'open'")
    due_date = _parse_due_date(body.dueDate, "dueDate")
    site_id = body.siteId

    # Load the project (404) + the site (404/400) and make the per-item
    # decision on the project's customer (T1/T2).
    probe = db.transaction(
        lambda conn: _load_project_and_site(
            conn, project_id=body.customerProjectId, site_id=site_id
        ),
        provider=deps.get_provider(),
    )
    _authorize_write(str(probe["id"]), str(probe["customer_external_id"]))
    assignment_domain.ensure_project_open(probe)

    item_id = str(uuid.uuid4())
    created_by = _actor()
    # add-entity-audit-trail: the audit actor (the verified caller) + the
    # request's correlation id, resolved before the transaction.
    actor = _audit_actor()
    correlation_id = _correlation_id()

    def work(conn: Any) -> tuple[dict[str, Any], list[Any]]:
        project = repository.get_project_by_id(conn, body.customerProjectId)
        if project is None:  # pragma: no cover — loaded above
            raise domain.not_found("customer project", body.customerProjectId)
        assignment_domain.ensure_project_open(project)
        # The creation transition entry (server-side; no ``from`` — the
        # contract's RaTransition.from is optional).
        transitions = [
            domain.transition_entry(
                from_status=None,
                to_status="open",
                at=datetime.now(UTC),
                by=created_by,
            )
        ]
        row = repository.insert_ra_item(
            conn,
            item_id=item_id,
            project_id=body.customerProjectId,
            site_id=site_id,
            ra_type=body.raType,
            title=body.title,
            description=body.description,
            owner=body.owner,
            status="open",
            due_date=due_date,
            transitions=json.dumps(transitions),
            created_by=created_by,
        )
        # add-entity-audit-trail (design › Workflows 7): the RAID-item
        # creation — one ``create`` entry, in this same transaction.
        audit.write(
            conn,
            entity_type="raItem",
            entity_id=item_id,
            action="create",
            actor=actor,
            correlation_id=correlation_id,
            new_values={
                "raType": body.raType,
                "title": body.title,
                "owner": body.owner,
                "status": "open",
            },
        )
        # Creation publishes exactly one RaItemStateChangeEvent (status
        # ``open``), in the same transaction.
        outbox = events.write_ra_item_state_change_event(conn, row=row)
        return row, [outbox]

    row, outbox_rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(outbox_rows, provider=deps.get_provider())
    return TmfResponse(
        201,
        events.ra_item_to_resource(row, BASE_PATH),
        headers={"Location": f"{BASE_PATH}/raItem/{item_id}"},
    )


def patch_ra_item(request: TmfRequest) -> TmfResponse:
    """``PATCH /tmf-api/projectManagement/v5/raItem/{id}`` (patchable
    ``title``/``description``/``owner``/``dueDate``/``status`` — T3)."""
    item_id = str(reads.uuid_or_404(reads.path_id(request, "raItem")))
    if request.json is None:
        raise domain.invalid_input("a merge-patch body is required")
    domain.validate_patch_keys(request.json, domain.RA_ITEM_PATCHABLE)
    try:
        body = RaItemPatch.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    # RC-1: explicit nulls — 400 on the non-nullable fields; ``dueDate: null``
    # is the documented clear.
    _reject_null_patch_fields(body, clearable=_CLEARABLE_PATCH_FIELDS)
    if body.status is not None and body.status not in domain.RA_STATUSES:
        raise domain.invalid_input(
            f"status must be one of {', '.join(domain.RA_STATUSES)}"
        )
    due_date = _parse_due_date(body.dueDate, "dueDate")

    row = db.transaction(
        lambda conn: repository.get_ra_item_by_id(conn, item_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise domain.not_found("ra item", item_id)
    project = _item_project(str(row["customer_project_id"]))
    _authorize_write(item_id, str(project["customer_external_id"]))
    assignment_domain.ensure_project_open(project)
    # add-entity-audit-trail: the audit actor (the verified caller) + the
    # request's correlation id, resolved before the transaction.
    actor = _audit_actor()
    correlation_id = _correlation_id()

    def work(conn: Any) -> tuple[dict[str, Any], list[Any]]:
        current = repository.get_ra_item_by_id(conn, item_id)
        if current is None:  # pragma: no cover — loaded above
            raise domain.not_found("ra item", item_id)
        current_project = repository.get_project_by_id(
            conn, str(current["customer_project_id"])
        )
        if current_project is None:  # pragma: no cover — the item references it
            raise domain.not_found(
                "customer project", str(current["customer_project_id"])
            )
        assignment_domain.ensure_project_open(current_project)
        outbox: list[Any] = []
        updated = current
        # RC-1: merge-patch semantics — a field present in the payload is
        # applied (an explicit ``dueDate: null`` clears); a field absent from
        # the payload keeps the current value. ``title``/``owner``/
        # ``description`` are non-nullable (nulls already rejected), so a
        # None here means "absent" → keep current; ``dueDate`` keys off
        # ``model_fields_set`` so an explicit null clears.
        if body.model_fields_set - {"status"}:
            new_title = body.title if "title" in body.model_fields_set else None
            new_description = (
                body.description if "description" in body.model_fields_set else None
            )
            new_owner = body.owner if "owner" in body.model_fields_set else None
            updated = repository.update_ra_item(
                conn,
                item_id=item_id,
                title=new_title if new_title is not None else str(current["title"]),
                description=(
                    new_description
                    if new_description is not None
                    else current.get("description")
                ),
                owner=new_owner if new_owner is not None else str(current["owner"]),
                due_date=(
                    due_date
                    if "dueDate" in body.model_fields_set
                    else current.get("due_date")
                ),
            )
            # add-entity-audit-trail (design › Workflows 7): the RAID-item
            # field update — one ``update`` entry with the changed-field
            # old/new map (owner assignment: old empty, new = assignee id;
            # due-date change), in this same transaction.
            old_map: dict[str, Any] = {}
            new_map: dict[str, Any] = {}
            if "title" in body.model_fields_set:
                old_map["title"] = current["title"]
                new_map["title"] = body.title
            if "description" in body.model_fields_set:
                old_map["description"] = current.get("description")
                new_map["description"] = body.description
            if "owner" in body.model_fields_set:
                old_map["owner"] = current.get("owner") or ""
                new_map["owner"] = body.owner
            if "dueDate" in body.model_fields_set:
                old_map["dueDate"] = _audit_iso(current.get("due_date"))
                new_map["dueDate"] = _audit_iso(due_date)
            audit.write(
                conn,
                entity_type="raItem",
                entity_id=item_id,
                action="update",
                actor=actor,
                correlation_id=correlation_id,
                old_values=old_map,
                new_values=new_map,
            )
        if body.status is not None and body.status != current["status"]:
            # The state machine is validated INSIDE the transaction against
            # the row as it stands (T10); the transitions entry is appended
            # server-side ({from, to, at, by} — the authenticated principal).
            domain.validate_ra_transition(
                current=str(current["status"]), target=body.status
            )
            entry = domain.transition_entry(
                from_status=str(current["status"]),
                to_status=body.status,
                at=datetime.now(UTC),
                by=_actor(),
            )
            applied = repository.guarded_status_update(
                conn,
                table="project_ra_item",
                item_id=item_id,
                from_status=str(current["status"]),
                to_status=body.status,
                transitions_json=json.dumps(
                    list(current.get("transitions") or []) + [entry]
                ),
            )
            if not applied:
                # A concurrent patch moved the status first: re-validate
                # against the reloaded row (409 when it is now terminal or
                # the transition is no longer allowed).
                reloaded = repository.get_ra_item_by_id(conn, item_id)
                if reloaded is None:  # pragma: no cover
                    raise domain.not_found("ra item", item_id)
                domain.validate_ra_transition(
                    current=str(reloaded["status"]), target=body.status
                )
                raise domain.state_conflict(
                    f"raItem: transition '{reloaded['status']}' → '{body.status}' "
                    "was applied concurrently; re-submit"
                )
            updated = repository.get_ra_item_by_id(conn, item_id) or updated
            outbox.append(events.write_ra_item_state_change_event(conn, row=updated))
            # add-entity-audit-trail (design › Workflows 7): the RAID-item
            # status transition — one ``stateChange`` entry (old/new status),
            # in this same transaction.
            audit.write(
                conn,
                entity_type="raItem",
                entity_id=item_id,
                action="stateChange",
                actor=actor,
                correlation_id=correlation_id,
                old_values={"status": str(current["status"])},
                new_values={"status": body.status},
            )
        return updated, outbox

    updated, outbox_rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(outbox_rows, provider=deps.get_provider())
    return TmfResponse(200, events.ra_item_to_resource(updated, BASE_PATH))


# --------------------------------------------------------------------------
# projectTask create/patch
# --------------------------------------------------------------------------


def create_project_task(request: TmfRequest) -> TmfResponse:
    """``POST /tmf-api/projectManagement/v5/projectTask``."""
    if request.json is None:
        raise domain.invalid_input("a projectTask body is required")
    try:
        body = ProjectTaskCreate.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    if not body.title.strip():
        raise domain.invalid_input("title must not be empty")
    # minLength 1 applies only when an owner is supplied (absent/null is the
    # PM-workspace default-owner path — contract › ProjectTaskCreate).
    if body.owner is not None and not body.owner.strip():
        raise domain.invalid_input("owner must not be empty")
    if body.status is not None and body.status != "open":
        raise domain.invalid_input("a new projectTask must start at status 'open'")
    due_date = _parse_due_date(body.dueDate, "dueDate")
    site_id = body.siteId

    probe = db.transaction(
        lambda conn: _load_project_and_site(
            conn, project_id=body.customerProjectId, site_id=site_id
        ),
        provider=deps.get_provider(),
    )
    _authorize_write(str(probe["id"]), str(probe["customer_external_id"]))
    assignment_domain.ensure_project_open(probe)

    item_id = str(uuid.uuid4())
    created_by = _actor()
    # add-entity-audit-trail: the audit actor (the verified caller) + the
    # request's correlation id, resolved before the transaction.
    actor = _audit_actor()
    correlation_id = _correlation_id()

    def work(conn: Any) -> tuple[dict[str, Any], list[Any]]:
        project = repository.get_project_by_id(conn, body.customerProjectId)
        if project is None:  # pragma: no cover — loaded above
            raise domain.not_found("customer project", body.customerProjectId)
        assignment_domain.ensure_project_open(project)
        # PM-workspace default owner: an absent/null owner reads the project's
        # current owner_user_id IN the creation transaction; an unassigned
        # project yields an owner-less task (m-2758).
        owner = body.owner
        if owner is None:
            owner = workspace_domain.default_task_owner(conn, body.customerProjectId)
        transitions = [
            domain.transition_entry(
                from_status=None,
                to_status="open",
                at=datetime.now(UTC),
                by=created_by,
            )
        ]
        row = repository.insert_task(
            conn,
            item_id=item_id,
            project_id=body.customerProjectId,
            site_id=site_id,
            title=body.title,
            description=body.description,
            owner=owner,
            status="open",
            due_date=due_date,
            transitions=json.dumps(transitions),
            created_by=created_by,
        )
        # add-entity-audit-trail (design › Workflows 7): the task creation —
        # one ``create`` entry, in this same transaction.
        audit.write(
            conn,
            entity_type="projectTask",
            entity_id=item_id,
            action="create",
            actor=actor,
            correlation_id=correlation_id,
            new_values={"title": body.title, "owner": owner, "status": "open"},
        )
        outbox = events.write_task_state_change_event(conn, row=row)
        return row, [outbox]

    row, outbox_rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(outbox_rows, provider=deps.get_provider())
    return TmfResponse(
        201,
        events.task_to_resource(row, BASE_PATH),
        headers={"Location": f"{BASE_PATH}/projectTask/{item_id}"},
    )


def patch_project_task(request: TmfRequest) -> TmfResponse:
    """``PATCH /tmf-api/projectManagement/v5/projectTask/{id}`` (patchable
    ``title``/``description``/``owner``/``dueDate``/``status`` — T3)."""
    item_id = str(reads.uuid_or_404(reads.path_id(request, "projectTask")))
    if request.json is None:
        raise domain.invalid_input("a merge-patch body is required")
    domain.validate_patch_keys(request.json, domain.PROJECT_TASK_PATCHABLE)
    try:
        body = ProjectTaskPatch.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    # RC-1: explicit nulls — 400 on the non-nullable fields; ``dueDate: null``
    # clears and ``owner: null`` returns the task to the open pool (m-2758).
    _reject_null_patch_fields(body, clearable=_TASK_CLEARABLE_PATCH_FIELDS)
    if body.status is not None and body.status not in domain.TASK_STATUSES:
        raise domain.invalid_input(
            f"status must be one of {', '.join(domain.TASK_STATUSES)}"
        )
    due_date = _parse_due_date(body.dueDate, "dueDate")

    row = db.transaction(
        lambda conn: repository.get_task_by_id(conn, item_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise domain.not_found("project task", item_id)
    project = _item_project(str(row["customer_project_id"]))
    _authorize_write(item_id, str(project["customer_external_id"]))
    assignment_domain.ensure_project_open(project)
    # add-entity-audit-trail: the audit actor (the verified caller) + the
    # request's correlation id, resolved before the transaction.
    actor = _audit_actor()
    correlation_id = _correlation_id()

    def work(conn: Any) -> tuple[dict[str, Any], list[Any]]:
        current = repository.get_task_by_id(conn, item_id)
        if current is None:  # pragma: no cover — loaded above
            raise domain.not_found("project task", item_id)
        current_project = repository.get_project_by_id(
            conn, str(current["customer_project_id"])
        )
        if current_project is None:  # pragma: no cover — the task references it
            raise domain.not_found(
                "customer project", str(current["customer_project_id"])
            )
        assignment_domain.ensure_project_open(current_project)
        outbox: list[Any] = []
        updated = current
        # RC-1: merge-patch semantics — a field present in the payload is
        # applied (an explicit ``dueDate: null`` clears and ``owner: null``
        # clears the owner); a field absent from the payload keeps the current
        # value. ``title``/``description`` are non-nullable (nulls already
        # rejected), so a None here means "absent" → keep current; ``owner``
        # and ``dueDate`` key off ``model_fields_set`` so an explicit null
        # clears (m-2758).
        if body.model_fields_set - {"status"}:
            new_title = body.title if "title" in body.model_fields_set else None
            new_description = (
                body.description if "description" in body.model_fields_set else None
            )
            if "owner" in body.model_fields_set:
                new_owner: str | None = body.owner
            else:
                existing_owner = current.get("owner")
                new_owner = str(existing_owner) if existing_owner is not None else None
            updated = repository.update_task(
                conn,
                item_id=item_id,
                title=new_title if new_title is not None else str(current["title"]),
                description=(
                    new_description
                    if new_description is not None
                    else current.get("description")
                ),
                owner=new_owner,
                due_date=(
                    due_date
                    if "dueDate" in body.model_fields_set
                    else current.get("due_date")
                ),
            )
            # add-entity-audit-trail (design › Workflows 7): the task field
            # update — one ``update`` entry with the changed-field old/new map
            # (owner assignment: old empty, new = assignee id; due-date
            # change), in this same transaction.
            old_map: dict[str, Any] = {}
            new_map: dict[str, Any] = {}
            if "title" in body.model_fields_set:
                old_map["title"] = current["title"]
                new_map["title"] = body.title
            if "description" in body.model_fields_set:
                old_map["description"] = current.get("description")
                new_map["description"] = body.description
            if "owner" in body.model_fields_set:
                old_map["owner"] = current.get("owner") or ""
                new_map["owner"] = body.owner
            if "dueDate" in body.model_fields_set:
                old_map["dueDate"] = _audit_iso(current.get("due_date"))
                new_map["dueDate"] = _audit_iso(due_date)
            audit.write(
                conn,
                entity_type="projectTask",
                entity_id=item_id,
                action="update",
                actor=actor,
                correlation_id=correlation_id,
                old_values=old_map,
                new_values=new_map,
            )
            # Contract › ProjectTaskPatch.owner: an owner change through PATCH
            # is recorded with actor and timestamp and publishes exactly one
            # ProjectTaskAssignmentChangeEvent (the same owner-change service
            # as the transfer command — m-2758).
            if "owner" in body.model_fields_set and new_owner != current.get("owner"):
                outbox.append(
                    workspace_domain.change_task_owner(
                        conn,
                        task=current,
                        new_owner=new_owner,
                        actor=_actor(),
                        event_action="reassigned",
                        now=datetime.now(UTC),
                    )
                )
        if body.status is not None and body.status != current["status"]:
            domain.validate_task_transition(
                current=str(current["status"]), target=body.status
            )
            entry = domain.transition_entry(
                from_status=str(current["status"]),
                to_status=body.status,
                at=datetime.now(UTC),
                by=_actor(),
            )
            applied = repository.guarded_status_update(
                conn,
                table="project_task",
                item_id=item_id,
                from_status=str(current["status"]),
                to_status=body.status,
                transitions_json=json.dumps(
                    list(current.get("transitions") or []) + [entry]
                ),
            )
            if not applied:
                reloaded = repository.get_task_by_id(conn, item_id)
                if reloaded is None:  # pragma: no cover
                    raise domain.not_found("project task", item_id)
                domain.validate_task_transition(
                    current=str(reloaded["status"]), target=body.status
                )
                raise domain.state_conflict(
                    f"projectTask: transition '{reloaded['status']}' → "
                    f"'{body.status}' was applied concurrently; re-submit"
                )
            updated = repository.get_task_by_id(conn, item_id) or updated
            outbox.append(events.write_task_state_change_event(conn, row=updated))
            # add-entity-audit-trail (design › Workflows 7): the task status
            # transition (completion / closure / recall) — one ``stateChange``
            # entry (old/new status), in this same transaction.
            audit.write(
                conn,
                entity_type="projectTask",
                entity_id=item_id,
                action="stateChange",
                actor=actor,
                correlation_id=correlation_id,
                old_values={"status": str(current["status"])},
                new_values={"status": body.status},
            )
        return updated, outbox

    updated, outbox_rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(outbox_rows, provider=deps.get_provider())
    return TmfResponse(200, events.task_to_resource(updated, BASE_PATH))


# --------------------------------------------------------------------------
# tmf_handler wiring (auth required-by-default; commands carry the gateway)
# --------------------------------------------------------------------------

create_customer_project_handler = tmf_handler(
    create_customer_project,
    idempotency=IdempotencySpec(required=True),
    handler_name="customerProject.create",
    auth=auth_config(),
)
patch_customer_project_handler = tmf_handler(
    patch_customer_project,
    idempotency=IdempotencySpec(required=True),
    handler_name="customerProject.patch",
    auth=auth_config(),
)
create_ra_item_handler = tmf_handler(
    create_ra_item,
    idempotency=IdempotencySpec(required=True),
    handler_name="raItem.create",
    auth=auth_config(),
)
patch_ra_item_handler = tmf_handler(
    patch_ra_item,
    idempotency=IdempotencySpec(required=True),
    handler_name="raItem.patch",
    auth=auth_config(),
)
create_project_task_handler = tmf_handler(
    create_project_task,
    idempotency=IdempotencySpec(required=True),
    handler_name="projectTask.create",
    auth=auth_config(),
)
patch_project_task_handler = tmf_handler(
    patch_project_task,
    idempotency=IdempotencySpec(required=True),
    handler_name="projectTask.patch",
    auth=auth_config(),
)
