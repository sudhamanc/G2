"""``userRole`` handler (task 4.2) — TMF672-shaped role assignments.

Operations (contract › /userRole): ``listUserRole``, ``createUserRole``,
``getUserRole``, ``deleteUserRole``. A role assignment writes
``identity_user_role`` **and** the Cognito group membership, with the audit
entry in the same DSQL transaction. Commands are idempotent
(``Idempotency-Key``); every operation is decided by the policy service
(``manageIdentity``) before any work.

List filtering/paging is applied in the handler over a fixed ``SELECT`` (no
dynamic SQL — AGENTS.md §8.4); the typed ``user_id``/``role_id`` columns and
the async index (migration 0008) are in place to push this to SQL as data
grows.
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

__all__ = ["UserRoleCreate", "handler", "user_role_business"]

_MANAGE_IDENTITY = "manageIdentity"
_IDENTITY_RESOURCE = "IdentityResource"

_SELECT_USER_ROLE = "SELECT id, user_id, role_id, assigned_at FROM identity_user_role"
_SELECT_ALL_USER_ROLES = _SELECT_USER_ROLE
_SELECT_USER_ROLE_BY_ID = _SELECT_USER_ROLE + " WHERE id = %s"
_SELECT_USER_ROLES_BY_USER = _SELECT_USER_ROLE + " WHERE user_id = %s"
_INSERT_USER_ROLE = (
    "INSERT INTO identity_user_role (id, user_id, role_id) VALUES (%s, %s, %s)"
)
_DELETE_USER_ROLE = "DELETE FROM identity_user_role WHERE id = %s"
_SELECT_ROLE_NAME = "SELECT name FROM identity_role WHERE id = %s"


class _Reference(BaseModel):
    """A TMF-style reference (at least one of ``id``/``href``)."""

    id: str | None = None
    href: str | None = None


class UserRoleCreate(BaseModel):
    """The ``UserRoleCreate`` request body (contract)."""

    user: _Reference
    role: _Reference


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _row_to_user_role(row: tuple[Any, ...]) -> dict[str, Any]:
    return resource(
        "UserRole",
        str(row[0]),
        user={"id": str(row[1])},
        role={"id": str(row[2])},
        assignedAt=_iso(row[3]),
    )


def _authorize() -> None:
    authorize(
        action=_MANAGE_IDENTITY,
        resource=_IDENTITY_RESOURCE,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def list_user_role(request: TmfRequest) -> TmfResponse:
    _authorize()
    offset, limit = parse_paging(request)
    user_filter = request.query.get("user")
    role_filter = request.query.get("role")

    def work(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_ALL_USER_ROLES))

    rows = db.transaction(work, provider=deps.get_provider())
    items = [_row_to_user_role(row) for row in rows]
    if user_filter:
        items = [item for item in items if item["user"]["id"] == user_filter]
    if role_filter:
        items = [item for item in items if item["role"]["id"] == role_filter]
    total = len(items)
    page = items[offset : offset + limit]
    return TmfResponse(
        200, apply_fields(page, request), headers=page_headers(total, len(page))
    )


def get_user_role(request: TmfRequest) -> TmfResponse:
    _authorize()
    user_role_id = uuid_or_404(path_id(request, "userRole"))

    def work(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_USER_ROLE_BY_ID, (user_role_id,)))

    rows = db.transaction(work, provider=deps.get_provider())
    if not rows:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(200, apply_fields_one(_row_to_user_role(rows[0]), request))


def create_user_role(request: TmfRequest) -> TmfResponse:
    _authorize()
    try:
        body = UserRoleCreate.model_validate(request.json)
    except ValidationError as exc:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput") from exc
    if body.user.id is None or body.role.id is None:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")

    user_sub = body.user.id
    role_id = uuid_or_404(body.role.id)

    # The role must exist (and we need its name for the Cognito group).
    def load_role(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_ROLE_NAME, (role_id,)))

    role_rows = db.transaction(load_role, provider=deps.get_provider())
    if not role_rows:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    role_name = str(role_rows[0][0])

    # The directory's group API takes the **username**, not the sub (the
    # reference id) — resolve before the membership grant (test-cld-1). An
    # unknown user cannot hold the grant: 404, and no row is written.
    username = deps.get_cognito().username_for_sub(user_sub)
    if username is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)

    # Duplicate assignment (user, role) → 409 (unique-constraint backstop).
    def load_existing(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_USER_ROLES_BY_USER, (user_sub,)))

    existing = db.transaction(load_existing, provider=deps.get_provider())
    if any(str(row[2]) == str(role_id) for row in existing):
        raise TmfApiError(TmfErrorKind.STATE_CONFLICT, reason="Conflict")

    new_id = uuid.uuid4()

    def work(conn: Any) -> None:
        conn.execute(_INSERT_USER_ROLE, (new_id, user_sub, role_id))
        write_audit_entry(conn, action="userRole.create", target=str(new_id))

    db.transaction(work, provider=deps.get_provider())
    # Group membership grant (the directory is the enforcement source); the
    # directory takes the username, not the sub (test-cld-1).
    deps.get_cognito().add_user_to_group(role_name, username)

    def reload(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_USER_ROLE_BY_ID, (new_id,)))

    rows = db.transaction(reload, provider=deps.get_provider())
    user_role_body = apply_fields_one(_row_to_user_role(rows[0]), request)
    return TmfResponse(
        201, user_role_body, headers={"Location": user_role_body["href"]}
    )


def delete_user_role(request: TmfRequest) -> TmfResponse:
    _authorize()
    user_role_id = uuid_or_404(path_id(request, "userRole"))

    def load(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_USER_ROLE_BY_ID, (user_role_id,)))

    rows = db.transaction(load, provider=deps.get_provider())
    if not rows:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    user_sub = str(rows[0][1])
    role_id = uuid_or_404(str(rows[0][2]))

    def load_role(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_ROLE_NAME, (role_id,)))

    role_rows = db.transaction(load_role, provider=deps.get_provider())
    role_name = str(role_rows[0][0]) if role_rows else None

    def work(conn: Any) -> None:
        conn.execute(_DELETE_USER_ROLE, (user_role_id,))
        write_audit_entry(conn, action="userRole.delete", target=str(user_role_id))

    db.transaction(work, provider=deps.get_provider())
    # Group membership revoke (best effort if the group is already gone).
    # The directory takes the username, not the sub (test-cld-1); a sub that
    # no longer exists in the directory cannot hold a membership, so the
    # revoke is skipped.
    if role_name is not None:
        username = deps.get_cognito().username_for_sub(user_sub)
        if username is not None:
            deps.get_cognito().remove_user_from_group(role_name, username)
    return TmfResponse(204, None)


def user_role_business(request: TmfRequest) -> TmfResponse:
    """Dispatch one ``/userRole`` request to its operation."""
    method = request.method.upper()
    if method in ("POST", "PATCH", "DELETE"):
        require_idempotency_key(request)
    if method == "GET":
        return (
            get_user_role(request)
            if path_id(request, "userRole")
            else list_user_role(request)
        )
    if method == "POST":
        return create_user_role(request)
    if method == "DELETE":
        return delete_user_role(request)
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


handler = tmf_handler(
    user_role_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="userRole",
    auth=auth_config(),
)
