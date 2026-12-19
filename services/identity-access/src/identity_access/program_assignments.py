"""``programAssignment`` handler (add-pm-assignment-and-checklists, task 5.1;
ADR-0024) — the PM-to-program-manager supervision assignments.

Operations (contract › /programAssignment): ``listProgramAssignment``,
``createProgramAssignment``, ``getProgramAssignment``,
``deleteProgramAssignment``. A supervision assignment writes
``identity_program_assignment`` — the **decision-time source of truth** the
shared policy helper reads (``supervisedPMs`` context + the ``assignedCustomers``
union). A change takes effect for the **very next** policy decision (no sync, no
redeployment): unassignment revokes the program manager's oversight on its next
request.

**Admin-only** — the ``manageIdentity`` decision rides the delivered
``adminFullAccess`` blanket (admin users only; no other permit lists the
action), so a non-admin caller is refused with a TMF 403 and nothing changes.
Both sides are validated through the shared directory helper (both users exist;
the project-manager side holds the project-manager role), an invalid target is a
TMF 400. Commands are idempotent (``Idempotency-Key``); every mutation writes
its ``identity_audit_entry`` row **in the same transaction** (the delivered
``assignments.py`` pattern, TM-5).
"""

from __future__ import annotations

import uuid
from datetime import datetime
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
from galaxy_common.db import _rows_of
from galaxy_common.directory import is_active_project_manager, is_active_user
from galaxy_common.policy import authorize
from pydantic import BaseModel, ValidationError

from identity_access import deps
from identity_access.audit import write_audit_entry
from identity_access.config import auth_config
from identity_access.tmf_helpers import (
    apply_fields,
    apply_fields_one,
    page_headers,
    parse_paging,
    path_id,
    require_idempotency_key,
    resource,
    uuid_or_404,
)

__all__ = ["ProgramAssignmentCreate", "handler", "program_assignment_business"]

_MANAGE_IDENTITY = "manageIdentity"
_IDENTITY_RESOURCE = "IdentityResource"

_SELECT_ASSIGNMENT = (
    "SELECT id, program_manager_user_id, project_manager_user_id, assigned_at "
    "FROM identity_program_assignment"
)
_SELECT_ALL_ASSIGNMENTS = _SELECT_ASSIGNMENT
_SELECT_ASSIGNMENT_BY_ID = _SELECT_ASSIGNMENT + " WHERE id = %s"
_SELECT_ASSIGNMENTS_BY_PGM = _SELECT_ASSIGNMENT + " WHERE program_manager_user_id = %s"
_SELECT_ASSIGNMENTS_BY_PM = _SELECT_ASSIGNMENT + " WHERE project_manager_user_id = %s"
_INSERT_ASSIGNMENT = (
    "INSERT INTO identity_program_assignment "
    "(id, program_manager_user_id, project_manager_user_id) VALUES (%s, %s, %s)"
)
_DELETE_ASSIGNMENT = "DELETE FROM identity_program_assignment WHERE id = %s"


class _Reference(BaseModel):
    """A TMF-style reference (at least one of ``id``/``href``)."""

    id: str | None = None
    href: str | None = None


class ProgramAssignmentCreate(BaseModel):
    """The ``ProgramAssignmentCreate`` request body (contract)."""

    programManager: _Reference
    projectManager: _Reference


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _row_to_assignment(row: tuple[Any, ...]) -> dict[str, Any]:
    return resource(
        "ProgramAssignment",
        str(row[0]),
        programManager={"id": str(row[1]), "@type": "User"},
        projectManager={"id": str(row[2]), "@type": "User"},
        assignedAt=_iso(row[3]),
    )


def _authorize() -> None:
    """The admin-only ``manageIdentity`` decision (rides the delivered
    ``adminFullAccess`` blanket — a non-admin caller is refused 403)."""
    authorize(
        action=_MANAGE_IDENTITY,
        resource=_IDENTITY_RESOURCE,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _validate_sides(pgm_sub: str, pm_sub: str) -> None:
    """Both sides through the shared directory helper: both users exist (and
    are active); the project-manager side holds the project-manager role. An
    invalid target is a TMF 400 (no assignment created)."""
    if not is_active_user(pgm_sub, provider=deps.get_provider()):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"program manager '{pgm_sub}' does not exist",
        )
    if not is_active_project_manager(pm_sub, provider=deps.get_provider()):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=(
                f"project manager '{pm_sub}' does not exist or does not hold "
                "the project-manager role"
            ),
        )


def list_assignment(request: TmfRequest) -> TmfResponse:
    _authorize()
    offset, limit = parse_paging(request)
    pgm_filter = request.query.get("programManager")
    pm_filter = request.query.get("projectManager")

    def work(conn: Any) -> list[tuple[Any, ...]]:
        if pgm_filter:
            return _rows_of(conn.execute(_SELECT_ASSIGNMENTS_BY_PGM, (pgm_filter,)))
        if pm_filter:
            return _rows_of(conn.execute(_SELECT_ASSIGNMENTS_BY_PM, (pm_filter,)))
        return _rows_of(conn.execute(_SELECT_ALL_ASSIGNMENTS))

    rows = db.transaction(work, provider=deps.get_provider())
    items = [_row_to_assignment(row) for row in rows]
    total = len(items)
    page = items[offset : offset + limit]
    return TmfResponse(
        200, apply_fields(page, request), headers=page_headers(total, len(page))
    )


def get_assignment(request: TmfRequest) -> TmfResponse:
    _authorize()
    assignment_id = uuid_or_404(path_id(request, "programAssignment"))

    def work(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_ASSIGNMENT_BY_ID, (assignment_id,)))

    rows = db.transaction(work, provider=deps.get_provider())
    if not rows:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(200, apply_fields_one(_row_to_assignment(rows[0]), request))


def create_assignment(request: TmfRequest) -> TmfResponse:
    _authorize()
    try:
        body = ProgramAssignmentCreate.model_validate(request.json)
    except ValidationError as exc:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput") from exc
    if body.programManager.id is None or body.projectManager.id is None:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")

    pgm_sub = body.programManager.id
    pm_sub = body.projectManager.id

    # Both sides validated through the directory helper (invalid → 400).
    _validate_sides(pgm_sub, pm_sub)

    # Duplicate supervision (pgm, pm) → 409 (the unique pair constraint).
    def load_existing(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_ASSIGNMENTS_BY_PGM, (pgm_sub,)))

    existing = db.transaction(load_existing, provider=deps.get_provider())
    if any(str(row[2]) == pm_sub for row in existing):
        raise TmfApiError(TmfErrorKind.STATE_CONFLICT, reason="Conflict")

    new_id = uuid.uuid4()

    def work(conn: Any) -> None:
        conn.execute(_INSERT_ASSIGNMENT, (new_id, pgm_sub, pm_sub))
        write_audit_entry(conn, action="programAssignment.create", target=str(new_id))

    db.transaction(work, provider=deps.get_provider())

    def reload(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_ASSIGNMENT_BY_ID, (new_id,)))

    rows = db.transaction(reload, provider=deps.get_provider())
    assignment_body = apply_fields_one(_row_to_assignment(rows[0]), request)
    return TmfResponse(
        201, assignment_body, headers={"Location": assignment_body["href"]}
    )


def delete_assignment(request: TmfRequest) -> TmfResponse:
    _authorize()
    assignment_id = uuid_or_404(path_id(request, "programAssignment"))

    def load(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_ASSIGNMENT_BY_ID, (assignment_id,)))

    rows = db.transaction(load, provider=deps.get_provider())
    if not rows:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)

    def work(conn: Any) -> None:
        conn.execute(_DELETE_ASSIGNMENT, (assignment_id,))
        write_audit_entry(
            conn, action="programAssignment.delete", target=str(assignment_id)
        )

    db.transaction(work, provider=deps.get_provider())
    return TmfResponse(204, None)


def program_assignment_business(request: TmfRequest) -> TmfResponse:
    """Dispatch one ``/programAssignment`` request to its operation."""
    method = request.method.upper()
    if method in ("POST", "DELETE"):
        require_idempotency_key(request)
    if method == "GET":
        return (
            get_assignment(request)
            if path_id(request, "programAssignment")
            else list_assignment(request)
        )
    if method == "POST":
        return create_assignment(request)
    if method == "DELETE":
        return delete_assignment(request)
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


handler = tmf_handler(
    program_assignment_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="programAssignment",
    auth=auth_config(),
)
