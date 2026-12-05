"""``user`` handler (task 4.3) — directory status mirror + deactivation.

Operations (contract › /user): ``listUser``, ``getUser``, ``deactivateUser``.
Deactivation calls the directory's ``AdminDisableUser`` (which blocks sign-in
and invalidates refresh-token sessions) and mirrors the ``disabled`` status in
``identity_user``, with the audit entry in the same DSQL transaction. The
``User`` resource's ``id`` is the Cognito ``sub`` (contract). Commands are
idempotent; every operation is decided by the policy service (``manageIdentity``).

The API ``id`` is the Cognito ``sub`` (``identity_user.user_id``); the table's
uuid ``id`` is internal.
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
    validate_enum_param,
)

__all__ = ["handler", "user_business"]

_MANAGE_IDENTITY = "manageIdentity"
_IDENTITY_RESOURCE = "IdentityResource"

_SELECT_USER = (
    "SELECT id, user_id, email, status, created_at, updated_at FROM identity_user"
)
_SELECT_ALL_USERS = _SELECT_USER
_SELECT_USER_BY_SUB = _SELECT_USER + " WHERE user_id = %s"
_UPDATE_USER_STATUS = (
    "UPDATE identity_user SET status = 'disabled', updated_at = now() "
    "WHERE user_id = %s"
)
_INSERT_USER = (
    "INSERT INTO identity_user (id, user_id, email, status) "
    "VALUES (%s, %s, %s, 'disabled')"
)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _row_to_user(row: tuple[Any, ...]) -> dict[str, Any]:
    # The API id is the Cognito sub (user_id), not the internal uuid PK.
    return resource(
        "User",
        str(row[1]),
        email=row[2],
        status=row[3],
        createdAt=_iso(row[4]),
        updatedAt=_iso(row[5]),
    )


def _authorize() -> None:
    authorize(
        action=_MANAGE_IDENTITY,
        resource=_IDENTITY_RESOURCE,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _email_from_cognito_response(response: dict[str, Any]) -> str | None:
    for attribute in response.get("Attributes", []) or []:
        if isinstance(attribute, dict) and attribute.get("Name") == "email":
            value = attribute.get("Value")
            return str(value) if value is not None else None
    return None


def list_user(request: TmfRequest) -> TmfResponse:
    _authorize()
    offset, limit = parse_paging(request)
    # The contract declares `status` as an enum (active/disabled); an invalid
    # or empty value is a schema violation → 400 (build-1 / D-2).
    validate_enum_param(request.query, "status", ("active", "disabled"))
    status_filter = request.query.get("status")

    def work(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_ALL_USERS))

    rows = db.transaction(work, provider=deps.get_provider())
    items = [_row_to_user(row) for row in rows]
    if status_filter:
        items = [item for item in items if item["status"] == status_filter]
    total = len(items)
    page = items[offset : offset + limit]
    return TmfResponse(
        200, apply_fields(page, request), headers=page_headers(total, len(page))
    )


def get_user(request: TmfRequest) -> TmfResponse:
    _authorize()
    sub = path_id(request, "user")
    if sub is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)

    def work(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_USER_BY_SUB, (sub,)))

    rows = db.transaction(work, provider=deps.get_provider())
    if not rows:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(200, apply_fields_one(_row_to_user(rows[0]), request))


def deactivate_user(request: TmfRequest) -> TmfResponse:
    _authorize()
    sub = path_id(request, "user")
    if sub is None or not request.path.rstrip("/").endswith("/deactivate"):
        raise TmfApiError(TmfErrorKind.NOT_FOUND)

    def load(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_USER_BY_SUB, (sub,)))

    rows = db.transaction(load, provider=deps.get_provider())
    if rows and str(rows[0][3]) == "disabled":
        # Already disabled (mirrored) → 409.
        raise TmfApiError(TmfErrorKind.STATE_CONFLICT, reason="Conflict")

    # The directory's admin API takes the **username**, not the sub (the
    # resource id) — resolve first (test-cld-1). An unknown sub is a 404.
    username = deps.get_cognito().username_for_sub(sub)
    if username is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)

    # The directory rejects sign-in; an unknown user is a 404.
    from botocore.exceptions import ClientError

    email: str | None = None
    try:
        response = deps.get_cognito().admin_disable_user(username)
        email = _email_from_cognito_response(response)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "UserNotFoundException":
            raise TmfApiError(TmfErrorKind.NOT_FOUND) from exc
        raise

    def work(conn: Any) -> None:
        if rows:
            conn.execute(_UPDATE_USER_STATUS, (sub,))
        else:
            conn.execute(_INSERT_USER, (uuid.uuid4(), sub, email))
        write_audit_entry(conn, action="user.deactivate", target=sub)

    db.transaction(work, provider=deps.get_provider())

    def reload(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_USER_BY_SUB, (sub,)))

    updated = db.transaction(reload, provider=deps.get_provider())
    return TmfResponse(200, apply_fields_one(_row_to_user(updated[0]), request))


def user_business(request: TmfRequest) -> TmfResponse:
    """Dispatch one ``/user`` request to its operation."""
    method = request.method.upper()
    if method == "POST":
        require_idempotency_key(request)
        return deactivate_user(request)
    if method == "GET":
        return get_user(request) if path_id(request, "user") else list_user(request)
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


handler = tmf_handler(
    user_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="user",
    auth=auth_config(),
)
