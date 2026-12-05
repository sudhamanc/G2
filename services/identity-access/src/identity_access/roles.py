"""``role`` handler (task 4.1) — TMF672-shaped named roles + Cognito groups.

Operations (contract › /role): ``listRole``, ``createRole``, ``getRole``,
``patchRole``. Commands (create/patch) require an ``Idempotency-Key`` and are
idempotent; reads are not. Every operation is decided by the policy service
(``manageIdentity`` on ``IdentityResource`` — admin-only via the Cedar admin
policy) before any work. A role change writes ``identity_role`` **and** its
Cognito group, with the audit entry in the same DSQL transaction.

**TM-04 merge-patch allowlist:** ``patchRole`` applies only ``name`` (for
non-system roles) and ``description``; ``id``, ``href``, ``@type``,
``isSystem``, ``createdAt`` and ``updatedAt`` are never applied even when
present in the body.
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
from pydantic import BaseModel, Field, ValidationError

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

__all__ = ["RoleCreate", "handler", "role_business"]

_MANAGE_IDENTITY = "manageIdentity"
_IDENTITY_RESOURCE = "IdentityResource"

_SELECT_ROLE = (
    "SELECT id, name, description, is_system, created_at, updated_at FROM identity_role"
)
_INSERT_ROLE = "INSERT INTO identity_role (id, name, description) VALUES (%s, %s, %s)"
_COUNT_ROLES = "SELECT COUNT(*) FROM identity_role"
_SELECT_ROLES_PAGE = (
    "SELECT id, name, description, is_system, created_at, updated_at "
    "FROM identity_role ORDER BY name LIMIT %s OFFSET %s"
)
_SELECT_ROLE_BY_ID = _SELECT_ROLE + " WHERE id = %s"
_SELECT_ROLE_BY_NAME = _SELECT_ROLE + " WHERE name = %s"

# TM-04: the merge-patch allowlist is exactly {name (non-system), description};
# the SQL is a fixed literal per allowed key combination (never built from the
# request — AGENTS.md §8.4 parameterized SQL only).
_UPDATE_ROLE_SQL: dict[tuple[str, ...], str] = {
    ("name",): "UPDATE identity_role SET name = %s, updated_at = now() WHERE id = %s",
    ("description",): (
        "UPDATE identity_role SET description = %s, updated_at = now() WHERE id = %s"
    ),
    ("description", "name"): (
        "UPDATE identity_role SET name = %s, description = %s, updated_at = now() "
        "WHERE id = %s"
    ),
}


class RoleCreate(BaseModel):
    """The ``RoleCreate`` request body (contract).

    ``name`` enforces the contract's ``minLength: 1`` (defect D-2): an empty
    name is a schema violation and is rejected with a 400, not accepted with a
    201.
    """

    name: str = Field(min_length=1)
    description: str | None = None


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _row_to_role(row: tuple[Any, ...]) -> dict[str, Any]:
    return resource(
        "Role",
        str(row[0]),
        name=row[1],
        description=row[2],
        isSystem=row[3],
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


def list_role(request: TmfRequest) -> TmfResponse:
    _authorize()
    offset, limit = parse_paging(request)

    def work(conn: Any) -> tuple[int, list[tuple[Any, ...]]]:
        total_rows = _rows_of(conn.execute(_COUNT_ROLES))
        total = int(total_rows[0][0]) if total_rows else 0
        rows = _rows_of(conn.execute(_SELECT_ROLES_PAGE, (limit, offset)))
        return total, rows

    total, rows = db.transaction(work, provider=deps.get_provider())
    items = apply_fields([_row_to_role(row) for row in rows], request)
    return TmfResponse(200, items, headers=page_headers(total, len(rows)))


def get_role(request: TmfRequest) -> TmfResponse:
    _authorize()
    role_id = uuid_or_404(path_id(request, "role"))

    def work(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_ROLE_BY_ID, (role_id,)))

    rows = db.transaction(work, provider=deps.get_provider())
    if not rows:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(200, apply_fields_one(_row_to_role(rows[0]), request))


def create_role(request: TmfRequest) -> TmfResponse:
    _authorize()
    try:
        body = RoleCreate.model_validate(request.json)
    except ValidationError as exc:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput") from exc

    new_id = uuid.uuid4()

    # ICA-10: directory-first. The backing Cognito group (get-or-create) is
    # created **before** the DSQL row commits: if the group call fails, no row
    # exists and the client can retry cleanly; if the DSQL write fails, the
    # (now orphaned) group is harmless — a re-create reuses it via
    # get-or-create. No divergence window where the row exists without its
    # group.
    deps.get_cognito().create_group(body.name)

    def work(conn: Any) -> None:
        conn.execute(_INSERT_ROLE, (new_id, body.name, body.description))
        write_audit_entry(conn, action="role.create", target=str(new_id))

    db.transaction(work, provider=deps.get_provider())

    def reload(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_ROLE_BY_ID, (new_id,)))

    rows = db.transaction(reload, provider=deps.get_provider())
    role_body = apply_fields_one(_row_to_role(rows[0]), request)
    return TmfResponse(201, role_body, headers={"Location": role_body["href"]})


def patch_role(request: TmfRequest) -> TmfResponse:
    _authorize()
    role_id = uuid_or_404(path_id(request, "role"))

    def load(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_ROLE_BY_ID, (role_id,)))

    rows = db.transaction(load, provider=deps.get_provider())
    if not rows:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    current = _row_to_role(rows[0])
    is_system = bool(rows[0][3])

    body = request.json or {}
    # TM-04 allowlist: only `name` (non-system) and `description` are applied;
    # id/href/@type/isSystem/createdAt/updatedAt are never applied.
    patch: dict[str, Any] = {}
    description = body.get("description")
    if isinstance(description, str):
        patch["description"] = description
    name = body.get("name")
    if isinstance(name, str) and name.strip() and not is_system:
        patch["name"] = name.strip()

    if patch:
        keys = tuple(sorted(patch))
        sql = _UPDATE_ROLE_SQL[keys]
        params: tuple[Any, ...]
        if keys == ("description", "name"):
            params = (patch["name"], patch["description"], role_id)
        elif keys == ("name",):
            params = (patch["name"], role_id)
        else:
            params = (patch["description"], role_id)

        def work(conn: Any) -> None:
            conn.execute(sql, params)
            write_audit_entry(conn, action="role.update", target=str(role_id))

        db.transaction(work, provider=deps.get_provider())

        # Rename the backing Cognito group for non-system roles (1:1 mapping).
        # ICA-10 / SR-05: the sequence is failure-safe — no step can leave a
        # stale privilege grant or lose a member:
        #
        # 1. create the new group (get-or-create);
        # 2. add every member to the new group (members are never removed
        #    from the old group before this succeeds — no member can lose
        #    its grant);
        # 3. explicitly remove every member from the old group (compensation:
        #    after this step the old group holds no members, so a failure at
        #    the delete below cannot leave a stale grant — the old group may
        #    survive, but empty);
        # 4. delete the old group.
        #
        # Every step is idempotent, so a client retry of the rename (the
        # idempotency record was cleared on the failure) converges to the
        # final state from any intermediate point.
        if "name" in patch:
            old_name = str(current["name"])
            new_name = str(patch["name"])
            if old_name != new_name:
                cognito = deps.get_cognito()
                members = _role_members(role_id)
                # The group APIs take the **username**, not the sub (the
                # assignment's user id) — resolve first (test-cld-1). A
                # member whose sub no longer exists in the directory cannot
                # hold a membership and is skipped.
                usernames = [
                    username
                    for username in (
                        cognito.username_for_sub(member) for member in members
                    )
                    if username is not None
                ]
                cognito.create_group(new_name)
                for username in usernames:
                    cognito.add_user_to_group(new_name, username)
                for username in usernames:
                    cognito.remove_user_from_group(old_name, username)
                cognito.delete_group(old_name)

    def reload(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_ROLE_BY_ID, (role_id,)))

    rows = db.transaction(reload, provider=deps.get_provider())
    return TmfResponse(200, apply_fields_one(_row_to_role(rows[0]), request))


def _role_members(role_id: uuid.UUID) -> list[str]:
    def work(conn: Any) -> list[str]:
        rows = _rows_of(
            conn.execute(
                "SELECT user_id FROM identity_user_role WHERE role_id = %s",
                (role_id,),
            )
        )
        return [str(row[0]) for row in rows]

    return db.transaction(work, provider=deps.get_provider())


def role_business(request: TmfRequest) -> TmfResponse:
    """Dispatch one ``/role`` request to its operation."""
    method = request.method.upper()
    if method in ("POST", "PATCH", "DELETE"):
        require_idempotency_key(request)
    if method == "GET":
        return get_role(request) if path_id(request, "role") else list_role(request)
    if method == "POST":
        return create_role(request)
    if method == "PATCH":
        return patch_role(request)
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


handler = tmf_handler(
    role_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="role",
    auth=auth_config(),
)
