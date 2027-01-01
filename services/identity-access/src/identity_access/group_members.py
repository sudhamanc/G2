"""``userGroupMember`` handler (add-user-groups task 3.3) — group-admin
membership administration (design › Decision 1, Decision 4, Decision 10,
Handlers steps 7–8; ADR-0051).

Operations (contract › /userGroupMember):

- ``createUserGroupMember`` — ``POST /userGroupMember`` adds an existing
  active user to a user group (201 + ``Location`` + ``UserGroupMember``);
- ``deleteUserGroupMember`` — ``DELETE /userGroupMember/{id}`` removes a
  membership (204, no body).

Cedar decides through the single group helper
:func:`identity_access.group_auth._authorize_group` (``manageGroupMembership``)
**before any load**: for ``POST`` the target group is the body's ``group.id``
extracted defensively from the raw JSON; for ``DELETE`` the target group is
read from the membership row (an absent row leaves ``targetGroup`` absent, so a
non-admin caller gets 403 in both the unknown and the other-group case — no
existence oracle; only a platform admin reaches the 404). A platform admin
passes through the delivered ``adminFullAccess`` blanket for any group; a
Client (M2M) token holds no permit and is refused 403.

The membership change and its ``identity_audit_entry`` row
(``userGroup.member.add`` / ``userGroup.member.remove``, target the group id)
commit in **one** OCC-retried DSQL transaction which first touches the group
row (``updated_at``) as the per-group serialization point. Validation (group
exists, active user, duplicate membership) runs inside that transaction and
raises the TMF error before any write (rollback, no audit row): an unknown
group is 404 for an admin, an unknown or disabled user is 400 ``InvalidInput``,
an existing membership is 409 ``Conflict``. Memberships take effect on the
next request through ``galaxy_common.directory`` (no cache).
"""

from __future__ import annotations

import logging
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
from galaxy_common.directory import display_names
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from identity_access import deps
from identity_access.audit import write_audit_entry
from identity_access.config import API_BASE_PATH, auth_config
from identity_access.group_auth import _authorize_group
from identity_access.tmf_helpers import (
    path_id,
    require_idempotency_key,
    resource,
    uuid_or_404,
)

__all__ = [
    "UserGroupMemberCreate",
    "create_user_group_member",
    "delete_user_group_member",
    "handler",
    "user_group_member_business",
]

_MANAGE_GROUP_MEMBERSHIP = "manageGroupMembership"
_MEMBER_RESOURCE = "UserGroupMember"

_logger = logging.getLogger(__name__)

#: Fixed SQL constants (parameterized only — AGENTS.md §8.4).
_UPDATE_GROUP_TOUCHED = (
    "UPDATE identity_user_group SET updated_at = now() WHERE id = %s"
)
_SELECT_GROUP_BY_ID = "SELECT id FROM identity_user_group WHERE id = %s"
_SELECT_ACTIVE_USER = (
    "SELECT user_id FROM identity_user WHERE user_id = %s AND status = 'active'"
)
_SELECT_MEMBERSHIP = (
    "SELECT id, group_id, user_id, added_at FROM identity_user_group_member"
)
_SELECT_MEMBERSHIP_BY_ID = _SELECT_MEMBERSHIP + " WHERE id = %s"
_SELECT_MEMBERSHIP_DUPLICATE = (
    "SELECT id FROM identity_user_group_member WHERE group_id = %s AND user_id = %s"
)
_SELECT_MEMBERSHIP_GROUP = (
    "SELECT group_id FROM identity_user_group_member WHERE id = %s"
)
_INSERT_MEMBERSHIP = (
    "INSERT INTO identity_user_group_member (id, group_id, user_id) VALUES (%s, %s, %s)"
)
_DELETE_MEMBERSHIP = "DELETE FROM identity_user_group_member WHERE id = %s"


class _Reference(BaseModel):
    """A TMF-style reference: ``id`` required, optional ``href``/``@type``."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    id: str = Field(min_length=1)
    href: str | None = None
    type: str | None = Field(default=None, alias="@type")


class UserGroupMemberCreate(BaseModel):
    """The ``UserGroupMemberCreate`` request body (closed model)."""

    model_config = ConfigDict(extra="forbid")

    group: _Reference
    user: _Reference


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _resolve_display_name(user_id: str) -> dict[str, str]:
    """Resolve the added member's display name in one directory read (design ›
    D7, Handlers). A directory failure fails closed 503 ``ServiceUnavailable``
    so the write transaction rolls the membership back."""
    try:
        return display_names([user_id], provider=deps.get_provider())
    except Exception as exc:
        _logger.warning(
            "identity directory read failed; failing closed",
            exc_info=exc,
            extra={"operation": "userGroupMember.displayName"},
        )
        raise TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="ServiceUnavailable",
            message="The identity directory is unreachable",
        ) from exc


def _row_to_member(row: tuple[Any, ...], display_name: str) -> dict[str, Any]:
    member_id = str(row[0])
    group_id = str(row[1])
    user_id = str(row[2])
    return resource(
        "UserGroupMember",
        member_id,
        group={
            "id": group_id,
            "href": f"{API_BASE_PATH}/userGroup/{group_id}",
            "@type": "UserGroup",
        },
        user={
            "id": user_id,
            "href": f"{API_BASE_PATH}/user/{user_id}",
            "@type": "User",
        },
        displayName=display_name,
        addedAt=_iso(row[3]),
    )


def _target_group_from_body(request: TmfRequest) -> str | None:
    """``body["group"]["id"]`` when it is a non-empty string, else ``None``.

    Extracted defensively from the raw JSON so Cedar decides **before** full
    validation: a group admin passes only when ``administeredGroups`` contains
    the body's group id, and a malformed body without a group id is denied 403
    for non-admins. Never trusted for validation — the parsed model re-validates
    the id.
    """
    body = request.json
    if not isinstance(body, dict):
        return None
    group = body.get("group")
    if not isinstance(group, dict):
        return None
    group_id = group.get("id")
    if isinstance(group_id, str) and group_id:
        return group_id
    return None


def _parse_member_create(request: TmfRequest) -> tuple[uuid.UUID, str]:
    """Validate the closed ``UserGroupMemberCreate`` body (400 on failure).

    Both ``group.id`` and ``user.id`` must be non-empty; ``group.id`` must be
    a well-formed uuid (a malformed id shape is a 400, never a DSQL error).
    """
    try:
        body = UserGroupMemberCreate.model_validate(request.json)
    except ValidationError as exc:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput") from exc
    group_text = body.group.id
    user_id = body.user.id
    if not group_text.strip() or not user_id.strip():
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")
    try:
        group_id = uuid.UUID(group_text)
    except ValueError as exc:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput") from exc
    return group_id, user_id


def create_user_group_member(request: TmfRequest) -> TmfResponse:
    """``POST /userGroupMember`` — decide, validate, add and audit in one
    transaction (201 + ``Location`` + ``UserGroupMember``)."""
    # Cedar decides before full validation/load: the target group is the
    # request's group.id. A group admin passes only when administeredGroups
    # contains it; a malformed body without a group id is denied 403 for
    # non-admins; an admin passes the blanket.
    _authorize_group(
        _MANAGE_GROUP_MEMBERSHIP,
        _MEMBER_RESOURCE,
        target_group=_target_group_from_body(request),
    )
    group_id, user_id = _parse_member_create(request)
    new_id = uuid.uuid4()

    def work(conn: Any) -> dict[str, str]:
        # Per-group serialization point: touch the group row first in the
        # same OCC-retried transaction as the child write and the audit row.
        conn.execute(_UPDATE_GROUP_TOUCHED, (group_id,))
        if not _rows_of(conn.execute(_SELECT_GROUP_BY_ID, (group_id,))):
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        if not _rows_of(conn.execute(_SELECT_ACTIVE_USER, (user_id,))):
            raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")
        if _rows_of(conn.execute(_SELECT_MEMBERSHIP_DUPLICATE, (group_id, user_id))):
            raise TmfApiError(TmfErrorKind.STATE_CONFLICT, reason="Conflict")
        conn.execute(_INSERT_MEMBERSHIP, (new_id, group_id, user_id))
        # Response label resolved in the write transaction: a directory
        # failure rolls the membership back to 503.
        names = _resolve_display_name(user_id)
        write_audit_entry(conn, action="userGroup.member.add", target=str(group_id))
        return names

    names = db.transaction(work, provider=deps.get_provider())

    def reload(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_MEMBERSHIP_BY_ID, (new_id,)))

    rows = db.transaction(reload, provider=deps.get_provider())
    if not rows:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    label = names.get(user_id) or user_id
    body = _row_to_member(rows[0], label)
    return TmfResponse(201, body, headers={"Location": body["href"]})


def delete_user_group_member(request: TmfRequest) -> TmfResponse:
    """``DELETE /userGroupMember/{id}`` — resolve the target group from the
    membership row, decide, then remove and audit in one transaction (204)."""
    member_id = uuid_or_404(path_id(request, "userGroupMember"))

    def load(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_MEMBERSHIP_BY_ID, (member_id,)))

    rows = db.transaction(load, provider=deps.get_provider())
    target_group = str(rows[0][1]) if rows else None

    # For DELETE the target group necessarily comes from the loaded membership
    # row: an absent row leaves targetGroup absent, so a non-admin caller gets
    # 403 in both the unknown and the other-group case (no existence oracle).
    _authorize_group(
        _MANAGE_GROUP_MEMBERSHIP,
        _MEMBER_RESOURCE,
        resource_id=str(member_id),
        target_group=target_group,
    )
    if not rows or target_group is None:
        # Admin only: a non-admin was already denied above.
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    group_id = uuid.UUID(target_group)

    def work(conn: Any) -> None:
        # Serialize on the group row first; a concurrently removed membership
        # rolls the transaction back with a 404 and writes no audit row.
        conn.execute(_UPDATE_GROUP_TOUCHED, (group_id,))
        if not _rows_of(conn.execute(_SELECT_MEMBERSHIP_GROUP, (member_id,))):
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        conn.execute(_DELETE_MEMBERSHIP, (member_id,))
        write_audit_entry(conn, action="userGroup.member.remove", target=str(group_id))

    db.transaction(work, provider=deps.get_provider())
    return TmfResponse(204, None)


def user_group_member_business(request: TmfRequest) -> TmfResponse:
    """Dispatch one ``/userGroupMember`` request to its operation."""
    method = request.method.upper()
    if method in ("POST", "PATCH", "DELETE"):
        require_idempotency_key(request)
    if method == "POST":
        return create_user_group_member(request)
    if method == "DELETE":
        return delete_user_group_member(request)
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


handler = tmf_handler(
    user_group_member_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="userGroupMember",
    auth=auth_config(),
)
