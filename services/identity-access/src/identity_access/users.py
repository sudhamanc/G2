"""``user`` handler (task 4.3) — directory status mirror + deactivation, and
the group-admin user directory search extension of ``GET /user``
(add-user-groups task 3.4).

Operations (contract › /user): ``listUser``, ``getUser``, ``deactivateUser``.
Deactivation calls the directory's ``AdminDisableUser`` (which blocks sign-in
and invalidates refresh-token sessions) and mirrors the ``disabled`` status in
``identity_user``, with the audit entry in the same DSQL transaction. The
``User`` resource's ``id`` is the Cognito ``sub`` (contract). Commands are
idempotent; every operation is decided by the policy service (``manageIdentity``).

``listUser`` with ``search`` present is decided by ``searchDirectoryUsers``
through the shared ``_authorize_group`` helper (design › Handlers step 9):
platform admins see every matching user, a group admin sees matching **active**
users only; matching is a case-insensitive substring of the recorded name or
the email address — never the user identifier and never a user with neither
name nor email — LIKE wildcards are escaped through the one shared
``galaxy_common.directory.escape_like``, and the term combines with ``status``
by AND (a non-admin's effective status is ``active``). Without ``search`` the
delivered admin-only list is unchanged.

``User`` resources carry the additive ``displayName`` (recorded name,
otherwise email address, otherwise identifier — resolved at read time from
``galaxy_common.directory``) and ``userGroups`` (the groups the user belongs
to, id and name) for ``getUser``, ``listUser`` and the search
(assign-projects-through-user-groups task 3.1; design › D7, Handlers;
contract › identity-access.yaml 1.4.0). The page's names and groups resolve in
one batched ``directory.display_names`` and one batched
``directory.group_names_for_users`` read (zero queries for an empty page); a
directory failure fails closed 503 ``ServiceUnavailable``. Role assignments
and direct customer assignments are never returned.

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
from galaxy_common.directory import (
    display_name,
    display_names,
    escape_like,
    group_names_for_users,
)
from galaxy_common.policy import authorize

from identity_access import deps
from identity_access.audit import write_audit_entry
from identity_access.config import auth_config
from identity_access.group_auth import _authorize_group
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

__all__ = ["escape_like", "handler", "user_business"]

_MANAGE_IDENTITY = "manageIdentity"
_IDENTITY_RESOURCE = "IdentityResource"
_SEARCH_ACTION = "searchDirectoryUsers"
_SEARCH_RESOURCE = "UserDirectory"

#: Contract ``search`` bounds (minLength 1 after trimming; maxLength 100).
_SEARCH_MIN_LENGTH = 1
_SEARCH_MAX_LENGTH = 100

#: Row layout: 0 id, 1 user_id, 2 email, 3 status, 4 created_at, 5 updated_at,
#: 6 display_name (the nullable recorded name; ``displayName`` resolves from
#: it with the email and identifier fallbacks at read time — design › D7).
_SELECT_USER = (
    "SELECT id, user_id, email, status, created_at, updated_at, display_name "
    "FROM identity_user"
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

#: Search SQL vocabulary (parameterized only; fixed constant suffixes). The
#: LIKE escape character is a literal backslash (`ESCAPE '\'`), matching
#: PostgreSQL's core string semantics on Aurora DSQL. Every search statement
#: is a statically constant module literal — no SQL is composed at runtime
#: (AGENTS.md §8.4, ADR-0033, `tests/repo/test_no_fstring_sql.py`).
#:
#: The search matches the recorded name or the email address only: the
#: display-name expression without its identifier fallback (a labeled user is
#: never matched by its identifier, and a user with neither a recorded name
#: nor an email is not matched; the pattern is bound as ``%{escape_like}%``).
_SEARCH_WHERE = (
    " WHERE COALESCE(NULLIF(btrim(display_name), ''), NULLIF(email, '')) "
    "ILIKE %s ESCAPE '\\'"
)
_SEARCH_STATUS_PARAM = " AND status = %s"
_SEARCH_ACTIVE = " AND status = 'active'"
_SEARCH_ORDER_PAGE = " ORDER BY user_id LIMIT %s OFFSET %s"
_COUNT_USER_SELECT = "SELECT COUNT(*) FROM identity_user"

#: Fail-closed directory wording (design › Error model, 503 ServiceUnavailable).
_DIRECTORY_UNAVAILABLE_MESSAGE = "The identity directory is unreachable"

#: Admin, no status filter.
_COUNT_SEARCH_ADMIN = _COUNT_USER_SELECT + _SEARCH_WHERE
_SELECT_SEARCH_ADMIN = _SELECT_USER + _SEARCH_WHERE + _SEARCH_ORDER_PAGE
#: Admin with an explicit ``status`` filter (``AND status = %s``).
_COUNT_SEARCH_ADMIN_STATUS = _COUNT_USER_SELECT + _SEARCH_WHERE + _SEARCH_STATUS_PARAM
_SELECT_SEARCH_ADMIN_STATUS = (
    _SELECT_USER + _SEARCH_WHERE + _SEARCH_STATUS_PARAM + _SEARCH_ORDER_PAGE
)
#: Non-admin: the effective status is always ``active``.
_COUNT_SEARCH_ACTIVE = _COUNT_USER_SELECT + _SEARCH_WHERE + _SEARCH_ACTIVE
_SELECT_SEARCH_ACTIVE = (
    _SELECT_USER + _SEARCH_WHERE + _SEARCH_ACTIVE + _SEARCH_ORDER_PAGE
)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _row_to_user(
    row: tuple[Any, ...],
    display: str,
    groups: list[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Build the ``User`` resource for one ``identity_user`` row.

    ``display`` is the resolved display name (``directory.display_name`` or
    the batched ``directory.display_names`` lookup); ``groups`` is the page's
    ``(id, name)`` pairs from ``directory.group_names_for_users`` (``None``
    omits the additive ``userGroups`` key). The API id is the Cognito sub
    (user_id), not the internal uuid PK.
    """
    user_groups = (
        None if groups is None else [{"id": gid, "name": name} for gid, name in groups]
    )
    return resource(
        "User",
        str(row[1]),
        email=row[2],
        status=row[3],
        createdAt=_iso(row[4]),
        updatedAt=_iso(row[5]),
        displayName=display,
        userGroups=user_groups,
    )


def _directory_unavailable(exc: Exception) -> TmfApiError:
    """Map a directory read failure to the fail-closed 503 (design › Error model)."""
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="ServiceUnavailable",
        message=_DIRECTORY_UNAVAILABLE_MESSAGE,
    )


def _user_items(rows: list[tuple[Any, ...]]) -> list[dict[str, Any]]:
    """Resolve ``displayName`` and ``userGroups`` for one page of user rows.

    One batched ``directory.display_names`` read and one batched
    ``directory.group_names_for_users`` read for the page; both helpers
    short-circuit an empty page with no query. A missing directory row falls
    back to the identifier; a directory failure fails closed 503.
    """
    user_ids = [str(row[1]) for row in rows]
    provider = deps.get_provider()
    try:
        names = display_names(user_ids, provider=provider)
        groups = group_names_for_users(user_ids, provider=provider)
    except TmfApiError:
        raise
    except Exception as exc:
        raise _directory_unavailable(exc) from exc
    return [
        _row_to_user(
            row,
            names.get(str(row[1]), str(row[1])),
            groups.get(str(row[1]), []),
        )
        for row in rows
    ]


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


def _search_users(request: TmfRequest, search_raw: str) -> TmfResponse:
    """``GET /user?search=…`` — the group-admin member-picker directory search.

    Validation (trim, 1–100 characters, ``status`` enum) runs before the Cedar
    decision; ``searchDirectoryUsers`` on ``UserDirectory`` is decided through
    the shared ``_authorize_group`` helper before any directory query. A
    non-admin's effective status is ``active``, so a requested disabled filter
    matches nothing and returns 200 empty without querying. The response items
    are ``User`` resources only (never roles or direct-customer joins).
    """
    search = search_raw.strip()
    if len(search) < _SEARCH_MIN_LENGTH or len(search) > _SEARCH_MAX_LENGTH:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")
    # The contract declares `status` as an enum (active/disabled); an invalid
    # or empty value is a schema violation → 400.
    validate_enum_param(request.query, "status", ("active", "disabled"))
    status_filter = request.query.get("status")

    scope = _authorize_group(_SEARCH_ACTION, _SEARCH_RESOURCE)
    offset, limit = parse_paging(request)

    is_admin = scope is None
    if not is_admin and (status_filter or "active") != "active":
        # A non-admin's effective status is `active`; a requested disabled
        # filter is a valid combination that matches nothing (no query).
        return TmfResponse(200, apply_fields([], request), headers=page_headers(0, 0))

    # The pattern is the escaped trimmed term bound as a parameter to the
    # constant ``ILIKE %s ESCAPE '\'`` predicate (case-insensitive in SQL).
    pattern = "%" + escape_like(search) + "%"
    if is_admin and status_filter:
        count_sql = _COUNT_SEARCH_ADMIN_STATUS
        page_sql = _SELECT_SEARCH_ADMIN_STATUS
        where_params: tuple[Any, ...] = (pattern, status_filter)
    elif is_admin:
        count_sql = _COUNT_SEARCH_ADMIN
        page_sql = _SELECT_SEARCH_ADMIN
        where_params = (pattern,)
    else:
        count_sql = _COUNT_SEARCH_ACTIVE
        page_sql = _SELECT_SEARCH_ACTIVE
        where_params = (pattern,)

    page_params = where_params + (limit, offset)

    def work(conn: Any) -> tuple[int, list[tuple[Any, ...]]]:
        count_rows = _rows_of(conn.execute(count_sql, where_params))
        total = int(count_rows[0][0]) if count_rows else 0
        rows = _rows_of(conn.execute(page_sql, page_params))
        return total, rows

    try:
        total, rows = db.transaction(work, provider=deps.get_provider())
    except TmfApiError:
        raise
    except Exception as exc:
        raise _directory_unavailable(exc) from exc
    items = _user_items(rows)
    return TmfResponse(
        200, apply_fields(items, request), headers=page_headers(total, len(items))
    )


def list_user(request: TmfRequest) -> TmfResponse:
    search = request.query.get("search")
    if search is not None:
        return _search_users(request, search)
    _authorize()
    offset, limit = parse_paging(request)
    # The contract declares `status` as an enum (active/disabled); an invalid
    # or empty value is a schema violation → 400 (build-1 / D-2).
    validate_enum_param(request.query, "status", ("active", "disabled"))
    status_filter = request.query.get("status")

    def work(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_ALL_USERS))

    try:
        rows = db.transaction(work, provider=deps.get_provider())
    except TmfApiError:
        raise
    except Exception as exc:
        raise _directory_unavailable(exc) from exc
    if status_filter:
        rows = [row for row in rows if str(row[3]) == status_filter]
    total = len(rows)
    page_rows = rows[offset : offset + limit]
    items = _user_items(page_rows)
    return TmfResponse(
        200, apply_fields(items, request), headers=page_headers(total, len(items))
    )


def get_user(request: TmfRequest) -> TmfResponse:
    _authorize()
    sub = path_id(request, "user")
    if sub is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)

    def work(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_USER_BY_SUB, (sub,)))

    try:
        rows = db.transaction(work, provider=deps.get_provider())
        if not rows:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        row = rows[0]
        sub_id = str(row[1])
        groups = group_names_for_users([sub_id], provider=deps.get_provider()).get(
            sub_id, []
        )
    except TmfApiError:
        raise
    except Exception as exc:
        raise _directory_unavailable(exc) from exc
    return TmfResponse(
        200,
        apply_fields_one(
            _row_to_user(row, display_name(row[6], row[2], row[1]), groups), request
        ),
    )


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
    row = updated[0]
    return TmfResponse(
        200,
        apply_fields_one(
            _row_to_user(row, display_name(row[6], row[2], row[1])), request
        ),
    )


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
