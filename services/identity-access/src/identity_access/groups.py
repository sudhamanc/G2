"""``userGroup`` handler (add-user-groups task 3.2) — TMF630 user groups.

Operations (contract › /userGroup): ``listUserGroup``, ``createUserGroup``,
``getUserGroup``, ``patchUserGroup``, ``deleteUserGroup``.

The group owns its name, administrators, members and covered customers across
the four additive ``identity_user_group*`` tables. Every operation decides
through the single group authorization helper
(:func:`identity_access.group_auth._authorize_group`): reads allow an admin or
a group admin over the group(s) they administer (the collection is
row-filtered, the item decision runs before any load so another or unknown
group is 403 with no existence oracle); every write is admin-only
(``manageUserGroup``) and decided before load. Commands require an
``Idempotency-Key`` (``IdempotencySpec(required=False)`` plus the dispatch
guard, the delivered identity-access posture) and repeat returns the stored
original status/body/headers.

Invariants (design › Data model, Error model): the name is trimmed, non-empty,
at most 200 characters, and unique case-insensitively through
``name_normalized`` (NFKC + casefold; duplicate → 409 ``Conflict``). At least
one administrator remains (empty ``administrators`` on create → 400; an empty
array in a merge patch → 409); administrators and members must be existing
**active** users and covered customers existing ``identity_demo_customer``
rows (unknown/inactive → 400 ``InvalidInput``, no write). Every mutation runs
in one OCC-retried transaction that validates references, writes/updates the
group row (the per-group serialization point; ``updated_at`` and, on rename,
``name``/``name_normalized``), diffs child sets (retained rows keep their ids)
and writes its audit row(s) in the **same** transaction (``userGroup.create``,
``userGroup.rename``, ``userGroup.admins.update``, ``userGroup.members.update``,
``userGroup.customers.update``, ``userGroup.delete``; target = group id). A
unique-constraint violation (``23505``) maps to 409; handler-side validation/
conflict/not-found refusals (400/404/409) write no audit row — Cedar denials
and outages are audited by ``authorize`` (``request.denied`` /
``request.unavailable``).

No events are emitted (ADR-0052 sync-only), no secrets are read or logged, and
logs carry only resource ids and correlation id.
"""

from __future__ import annotations

import unicodedata
import uuid
from collections.abc import Iterable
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
from galaxy_common.directory import DirectoryScope
from pydantic import BaseModel, ConfigDict, Field, ValidationError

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
    uuid_or_404,
)

__all__ = ["UserGroupCreate", "UserGroupUpdate", "handler", "user_group_business"]

_READ_USER_GROUP = "readUserGroup"
_MANAGE_USER_GROUP = "manageUserGroup"
_USER_GROUP = "UserGroup"
_USER_GROUP_COLLECTION = "UserGroupCollection"

_MAX_NAME_LENGTH = 200
_MAX_REFERENCES = 200

_SELECT_GROUP_BY_ID = (
    "SELECT id, name, created_at, updated_at FROM identity_user_group WHERE id = %s"
)
_SELECT_GROUP_NAME_BY_ID = (
    "SELECT id, name, name_normalized FROM identity_user_group WHERE id = %s"
)
_SELECT_GROUP_ID_BY_ID = "SELECT id FROM identity_user_group WHERE id = %s"
_COUNT_GROUPS = "SELECT COUNT(*) FROM identity_user_group"
_SELECT_GROUPS_PAGE = (
    "SELECT id, name, created_at, updated_at FROM identity_user_group "
    "ORDER BY name_normalized LIMIT %s OFFSET %s"
)
_COUNT_ADMINISTERED_GROUPS = (
    "SELECT COUNT(*) FROM identity_user_group WHERE id = ANY(%s)"
)
_SELECT_ADMINISTERED_GROUPS_PAGE = (
    "SELECT id, name, created_at, updated_at FROM identity_user_group "
    "WHERE id = ANY(%s) ORDER BY name_normalized LIMIT %s OFFSET %s"
)
_SELECT_GROUP_BY_NAME_NORMALIZED = (
    "SELECT id FROM identity_user_group WHERE name_normalized = %s"
)
_SELECT_OTHER_GROUP_BY_NAME_NORMALIZED = (
    "SELECT id FROM identity_user_group WHERE name_normalized = %s AND id <> %s"
)

_SELECT_ADMINS_BY_GROUP = (
    "SELECT user_id FROM identity_user_group_admin WHERE group_id = %s ORDER BY user_id"
)
_SELECT_MEMBERS_BY_GROUP = (
    "SELECT id, user_id, added_at FROM identity_user_group_member "
    "WHERE group_id = %s ORDER BY user_id"
)
_SELECT_CUSTOMERS_BY_GROUP = (
    "SELECT customer_key FROM identity_user_group_customer "
    "WHERE group_id = %s ORDER BY customer_key"
)
_SELECT_ADMINS_BY_GROUPS = (
    "SELECT group_id, user_id FROM identity_user_group_admin "
    "WHERE group_id = ANY(%s) ORDER BY user_id"
)
_SELECT_MEMBERS_BY_GROUPS = (
    "SELECT id, group_id, user_id, added_at FROM identity_user_group_member "
    "WHERE group_id = ANY(%s) ORDER BY user_id"
)
_SELECT_CUSTOMERS_BY_GROUPS = (
    "SELECT group_id, customer_key FROM identity_user_group_customer "
    "WHERE group_id = ANY(%s) ORDER BY customer_key"
)

_SELECT_ADMIN_ROWS_BY_GROUP = (
    "SELECT id, user_id FROM identity_user_group_admin WHERE group_id = %s"
)
_SELECT_MEMBER_ROWS_BY_GROUP = (
    "SELECT id, user_id, added_at FROM identity_user_group_member WHERE group_id = %s"
)
_SELECT_CUSTOMER_ROWS_BY_GROUP = (
    "SELECT id, customer_key FROM identity_user_group_customer WHERE group_id = %s"
)
_COUNT_ADMINS = "SELECT COUNT(*) FROM identity_user_group_admin WHERE group_id = %s"

_SELECT_ACTIVE_USERS = (
    "SELECT user_id FROM identity_user WHERE user_id = ANY(%s) AND status = 'active'"
)
_SELECT_CUSTOMERS = (
    "SELECT customer_key FROM identity_demo_customer WHERE customer_key = ANY(%s)"
)

_INSERT_GROUP = (
    "INSERT INTO identity_user_group (id, name, name_normalized) VALUES (%s, %s, %s)"
)
_INSERT_GROUP_ADMIN = (
    "INSERT INTO identity_user_group_admin (id, group_id, user_id) VALUES (%s, %s, %s)"
)
_INSERT_GROUP_MEMBER = (
    "INSERT INTO identity_user_group_member (id, group_id, user_id) VALUES (%s, %s, %s)"
)
_INSERT_GROUP_CUSTOMER = (
    "INSERT INTO identity_user_group_customer (id, group_id, customer_key) "
    "VALUES (%s, %s, %s)"
)
_UPDATE_GROUP_TOUCH = "UPDATE identity_user_group SET updated_at = now() WHERE id = %s"
_UPDATE_GROUP_RENAME = (
    "UPDATE identity_user_group SET name = %s, name_normalized = %s, "
    "updated_at = now() WHERE id = %s"
)
_DELETE_ADMIN = (
    "DELETE FROM identity_user_group_admin WHERE group_id = %s AND user_id = %s"
)
_DELETE_MEMBER = (
    "DELETE FROM identity_user_group_member WHERE group_id = %s AND user_id = %s"
)
_DELETE_CUSTOMER = (
    "DELETE FROM identity_user_group_customer WHERE group_id = %s AND customer_key = %s"
)
_DELETE_ADMINS_BY_GROUP = "DELETE FROM identity_user_group_admin WHERE group_id = %s"
_DELETE_MEMBERS_BY_GROUP = "DELETE FROM identity_user_group_member WHERE group_id = %s"
_DELETE_CUSTOMERS_BY_GROUP = (
    "DELETE FROM identity_user_group_customer WHERE group_id = %s"
)
_DELETE_GROUP = "DELETE FROM identity_user_group WHERE id = %s"


class _Reference(BaseModel):
    """A TMF-style reference resolved by ``id``; ``href``/``@type`` ignored."""

    id: str = Field(min_length=1)


class UserGroupCreate(BaseModel):
    """The ``UserGroupCreate`` request body (contract; closed model).

    ``name`` has no Pydantic length bound: the handler trims it and refuses
    blank or >200 characters (a name with surrounding whitespace that trims to
    200 characters is valid). ``administrators`` enforces the contract's
    ``minItems: 1``; all three arrays are bounded to 200 references per write.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    administrators: list[_Reference] = Field(min_length=1, max_length=_MAX_REFERENCES)
    members: list[_Reference] = Field(default_factory=list, max_length=_MAX_REFERENCES)
    coveredCustomers: list[_Reference] = Field(
        default_factory=list, max_length=_MAX_REFERENCES
    )


class UserGroupUpdate(BaseModel):
    """The ``UserGroupUpdate`` JSON merge-patch payload (contract).

    An absent field stays unchanged; a present array replaces the whole set; a
    ``null`` value is a member of ``model_fields_set`` with value ``None`` and
    is refused 400 by the handler (``name`` has no length bound for the same
    trim-first reason as create). Unknown members are ignored (RFC 7386), so
    they can never be mass-assigned.
    """

    name: str | None = None
    administrators: list[_Reference] | None = Field(
        default=None, max_length=_MAX_REFERENCES
    )
    members: list[_Reference] | None = Field(default=None, max_length=_MAX_REFERENCES)
    coveredCustomers: list[_Reference] | None = Field(
        default=None, max_length=_MAX_REFERENCES
    )


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _normalize_name(name: str) -> str:
    """``name_normalized``: NFKC + casefold of the trimmed name."""
    return unicodedata.normalize("NFKC", name.strip()).casefold()


def _validate_name(value: str) -> tuple[str, str]:
    """Trim and validate a group name; return ``(name, name_normalized)``."""
    name = value.strip()
    if not name or len(name) > _MAX_NAME_LENGTH:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")
    return name, _normalize_name(name)


def _dedupe(values: Iterable[str]) -> list[str]:
    """Collapse duplicate ids preserving first-seen order."""
    return list(dict.fromkeys(values))


def _reference_ids(refs: Iterable[_Reference]) -> list[str]:
    return _dedupe(ref.id for ref in refs)


def _user_ref(user_id: str) -> dict[str, Any]:
    return resource("User", user_id)


def _customer_ref(customer_key: str) -> dict[str, Any]:
    return resource("DemoCustomer", customer_key)


def _member_ref(member_id: Any, user_id: Any, added_at: Any) -> dict[str, Any]:
    """A ``UserGroupMemberRef`` entry of ``UserGroup.members``."""
    return resource(
        "UserGroupMember",
        str(member_id),
        user=_user_ref(str(user_id)),
        addedAt=_iso(added_at),
    )


def _assemble_group(
    row: tuple[Any, ...],
    admins: list[str],
    members: list[tuple[Any, Any, Any]],
    customers: list[str],
) -> dict[str, Any]:
    group_id, name, created_at, updated_at = row
    return resource(
        "UserGroup",
        str(group_id),
        name=str(name),
        administrators=[_user_ref(admin) for admin in admins],
        members=[
            _member_ref(member_id, user_id, added_at)
            for member_id, user_id, added_at in members
        ],
        coveredCustomers=[_customer_ref(customer) for customer in customers],
        createdAt=_iso(created_at),
        updatedAt=_iso(updated_at),
    )


def _load_group(conn: Any, group_id: uuid.UUID) -> dict[str, Any] | None:
    """Read one group and its three child sets in the caller's transaction."""
    rows = _rows_of(conn.execute(_SELECT_GROUP_BY_ID, (group_id,)))
    if not rows:
        return None
    admins = _rows_of(conn.execute(_SELECT_ADMINS_BY_GROUP, (group_id,)))
    members = _rows_of(conn.execute(_SELECT_MEMBERS_BY_GROUP, (group_id,)))
    customers = _rows_of(conn.execute(_SELECT_CUSTOMERS_BY_GROUP, (group_id,)))
    return _assemble_group(
        rows[0],
        [str(row[0]) for row in admins],
        [(row[0], row[1], row[2]) for row in members],
        [str(row[0]) for row in customers],
    )


def _read_group(group_id: uuid.UUID) -> dict[str, Any] | None:
    def work(conn: Any) -> dict[str, Any] | None:
        return _load_group(conn, group_id)

    return db.transaction(work, provider=deps.get_provider())


def _validate_user_references(conn: Any, user_ids: list[str]) -> None:
    """Every referenced user must exist in ``identity_user`` with active status."""
    if not user_ids:
        return
    rows = _rows_of(conn.execute(_SELECT_ACTIVE_USERS, (user_ids,)))
    found = {str(row[0]) for row in rows}
    for user_id in user_ids:
        if user_id not in found:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"unknown or inactive user: {user_id}",
            )


def _validate_customer_references(conn: Any, customer_keys: list[str]) -> None:
    """Every referenced customer must exist in ``identity_demo_customer``."""
    if not customer_keys:
        return
    rows = _rows_of(conn.execute(_SELECT_CUSTOMERS, (customer_keys,)))
    found = {str(row[0]) for row in rows}
    for customer_key in customer_keys:
        if customer_key not in found:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"unknown customer: {customer_key}",
            )


def _groups_page(
    conn: Any, scope: DirectoryScope | None, limit: int, offset: int
) -> tuple[int, list[tuple[Any, ...]]]:
    """Count and page the groups visible to the caller in one read transaction."""
    if scope is None:
        total_rows = _rows_of(conn.execute(_COUNT_GROUPS))
        rows = _rows_of(conn.execute(_SELECT_GROUPS_PAGE, (limit, offset)))
    else:
        group_ids = [uuid.UUID(group_id) for group_id in scope.administered_groups]
        total_rows = _rows_of(conn.execute(_COUNT_ADMINISTERED_GROUPS, (group_ids,)))
        rows = _rows_of(
            conn.execute(_SELECT_ADMINISTERED_GROUPS_PAGE, (group_ids, limit, offset))
        )
    total = int(total_rows[0][0]) if total_rows else 0
    return total, rows


def _assemble_page(conn: Any, rows: list[tuple[Any, ...]]) -> list[dict[str, Any]]:
    """Load the child sets for the page's group ids and assemble the bodies."""
    page_ids = [row[0] for row in rows]
    if not page_ids:
        return []
    admins = _rows_of(conn.execute(_SELECT_ADMINS_BY_GROUPS, (page_ids,)))
    members = _rows_of(conn.execute(_SELECT_MEMBERS_BY_GROUPS, (page_ids,)))
    customers = _rows_of(conn.execute(_SELECT_CUSTOMERS_BY_GROUPS, (page_ids,)))

    admins_by_group: dict[str, list[str]] = {}
    for group_id, user_id in admins:
        admins_by_group.setdefault(str(group_id), []).append(str(user_id))
    members_by_group: dict[str, list[tuple[Any, Any, Any]]] = {}
    for member_id, group_id, user_id, added_at in members:
        members_by_group.setdefault(str(group_id), []).append(
            (member_id, user_id, added_at)
        )
    customers_by_group: dict[str, list[str]] = {}
    for group_id, customer_key in customers:
        customers_by_group.setdefault(str(group_id), []).append(str(customer_key))

    return [
        _assemble_group(
            row,
            admins_by_group.get(str(row[0]), []),
            members_by_group.get(str(row[0]), []),
            customers_by_group.get(str(row[0]), []),
        )
        for row in rows
    ]


def list_user_group(request: TmfRequest) -> TmfResponse:
    """``GET /userGroup`` — admin: every group; group admin: administered only."""
    scope = _authorize_group(_READ_USER_GROUP, _USER_GROUP_COLLECTION)
    offset, limit = parse_paging(request)

    def work(conn: Any) -> tuple[int, list[dict[str, Any]]]:
        total, rows = _groups_page(conn, scope, limit, offset)
        return total, _assemble_page(conn, rows)

    total, items = db.transaction(work, provider=deps.get_provider())
    page = apply_fields(items, request)
    return TmfResponse(200, page, headers=page_headers(total, len(page)))


def get_user_group(request: TmfRequest) -> TmfResponse:
    """``GET /userGroup/{id}`` — decide before load (no existence oracle)."""
    raw_id = path_id(request, "userGroup")
    _authorize_group(
        _READ_USER_GROUP,
        _USER_GROUP,
        resource_id=raw_id,
        target_group=raw_id,
    )
    group_id = uuid_or_404(raw_id)

    def work(conn: Any) -> dict[str, Any] | None:
        return _load_group(conn, group_id)

    body = db.transaction(work, provider=deps.get_provider())
    if body is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(200, apply_fields_one(body, request))


def create_user_group(request: TmfRequest) -> TmfResponse:
    """``POST /userGroup`` — admin-only create; validation, inserts and audit
    commit in one OCC-retried transaction."""
    _authorize_group(_MANAGE_USER_GROUP, _USER_GROUP)
    payload = request.json if isinstance(request.json, dict) else {}
    try:
        body = UserGroupCreate.model_validate(payload)
    except ValidationError as exc:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput") from exc

    name, name_normalized = _validate_name(body.name)
    admin_ids = _reference_ids(body.administrators)
    member_ids = _reference_ids(body.members)
    customer_keys = _reference_ids(body.coveredCustomers)
    new_id = uuid.uuid4()

    def work(conn: Any) -> None:
        _validate_user_references(conn, list(dict.fromkeys([*admin_ids, *member_ids])))
        _validate_customer_references(conn, customer_keys)
        duplicate_rows = _rows_of(
            conn.execute(_SELECT_GROUP_BY_NAME_NORMALIZED, (name_normalized,))
        )
        if duplicate_rows:
            raise TmfApiError(TmfErrorKind.STATE_CONFLICT, reason="Conflict")
        conn.execute(_INSERT_GROUP, (new_id, name, name_normalized))
        for admin_id in admin_ids:
            conn.execute(_INSERT_GROUP_ADMIN, (uuid.uuid4(), new_id, admin_id))
        for member_id in member_ids:
            conn.execute(_INSERT_GROUP_MEMBER, (uuid.uuid4(), new_id, member_id))
        for customer_key in customer_keys:
            conn.execute(_INSERT_GROUP_CUSTOMER, (uuid.uuid4(), new_id, customer_key))
        write_audit_entry(conn, action="userGroup.create", target=str(new_id))

    db.transaction(work, provider=deps.get_provider())

    reloaded = _read_group(new_id)
    if reloaded is None:
        raise RuntimeError("created user group could not be reloaded")
    group_body = apply_fields_one(reloaded, request)
    return TmfResponse(201, group_body, headers={"Location": group_body["href"]})


def patch_user_group(request: TmfRequest) -> TmfResponse:
    """``PATCH /userGroup/{id}`` — admin-only merge patch; absent field stays
    unchanged, a present array replaces the set, ``null`` is 400, empty
    ``administrators`` is 409; one audit row per changed aspect in the same
    transaction (none when there is no effective change)."""
    raw_id = path_id(request, "userGroup")
    _authorize_group(_MANAGE_USER_GROUP, _USER_GROUP, resource_id=raw_id)
    group_id = uuid_or_404(raw_id)
    payload = request.json if isinstance(request.json, dict) else {}
    try:
        update = UserGroupUpdate.model_validate(payload)
    except ValidationError as exc:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput") from exc

    provided = update.model_fields_set
    new_name: str | None = None
    new_name_normalized: str | None = None
    if "name" in provided:
        if update.name is None:
            raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")
        new_name, new_name_normalized = _validate_name(update.name)
    admin_ids: list[str] | None = None
    if "administrators" in provided:
        if update.administrators is None:
            raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")
        admin_ids = _reference_ids(update.administrators)
        if not admin_ids:
            raise TmfApiError(TmfErrorKind.STATE_CONFLICT, reason="Conflict")
    member_ids: list[str] | None = None
    if "members" in provided:
        if update.members is None:
            raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")
        member_ids = _reference_ids(update.members)
    customer_keys: list[str] | None = None
    if "coveredCustomers" in provided:
        if update.coveredCustomers is None:
            raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")
        customer_keys = _reference_ids(update.coveredCustomers)

    def work(conn: Any) -> None:
        # Read the current row first: absent → 404 (rollback, no audit).
        current_rows = _rows_of(conn.execute(_SELECT_GROUP_NAME_BY_ID, (group_id,)))
        if not current_rows:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        current_name = str(current_rows[0][1])
        if new_name is not None and new_name_normalized is not None:
            duplicate_rows = _rows_of(
                conn.execute(
                    _SELECT_OTHER_GROUP_BY_NAME_NORMALIZED,
                    (new_name_normalized, group_id),
                )
            )
            if duplicate_rows:
                raise TmfApiError(TmfErrorKind.STATE_CONFLICT, reason="Conflict")
            # Serialization write on the group row (rename carries the new
            # name columns); every mutation touches the row in its transaction.
            conn.execute(
                _UPDATE_GROUP_RENAME,
                (new_name, new_name_normalized, group_id),
            )
        else:
            conn.execute(_UPDATE_GROUP_TOUCH, (group_id,))

        reference_user_ids: list[str] = []
        if admin_ids is not None:
            reference_user_ids.extend(admin_ids)
        if member_ids is not None:
            reference_user_ids.extend(member_ids)
        _validate_user_references(conn, _dedupe(reference_user_ids))
        if customer_keys is not None:
            _validate_customer_references(conn, customer_keys)

        changed_actions: list[str] = []
        if new_name is not None and new_name != current_name:
            changed_actions.append("userGroup.rename")

        current_admin_rows = _rows_of(
            conn.execute(_SELECT_ADMIN_ROWS_BY_GROUP, (group_id,))
        )
        if admin_ids is not None:
            current_admins = {str(row[1]) for row in current_admin_rows}
            desired_admins = set(admin_ids)
            removed_admins = sorted(current_admins - desired_admins)
            added_admins = [
                user_id for user_id in admin_ids if user_id not in current_admins
            ]
            for user_id in removed_admins:
                conn.execute(_DELETE_ADMIN, (group_id, user_id))
            for user_id in added_admins:
                conn.execute(_INSERT_GROUP_ADMIN, (uuid.uuid4(), group_id, user_id))
            if removed_admins or added_admins:
                changed_actions.append("userGroup.admins.update")

        current_member_rows = _rows_of(
            conn.execute(_SELECT_MEMBER_ROWS_BY_GROUP, (group_id,))
        )
        if member_ids is not None:
            current_members = {str(row[1]) for row in current_member_rows}
            desired_members = set(member_ids)
            removed_members = sorted(current_members - desired_members)
            added_members = [
                user_id for user_id in member_ids if user_id not in current_members
            ]
            for user_id in removed_members:
                conn.execute(_DELETE_MEMBER, (group_id, user_id))
            for user_id in added_members:
                conn.execute(_INSERT_GROUP_MEMBER, (uuid.uuid4(), group_id, user_id))
            if removed_members or added_members:
                changed_actions.append("userGroup.members.update")

        current_customer_rows = _rows_of(
            conn.execute(_SELECT_CUSTOMER_ROWS_BY_GROUP, (group_id,))
        )
        if customer_keys is not None:
            current_customers = {str(row[1]) for row in current_customer_rows}
            desired_customers = set(customer_keys)
            removed_customers = sorted(current_customers - desired_customers)
            added_customers = [
                customer_key
                for customer_key in customer_keys
                if customer_key not in current_customers
            ]
            for customer_key in removed_customers:
                conn.execute(_DELETE_CUSTOMER, (group_id, customer_key))
            for customer_key in added_customers:
                conn.execute(
                    _INSERT_GROUP_CUSTOMER, (uuid.uuid4(), group_id, customer_key)
                )
            if removed_customers or added_customers:
                changed_actions.append("userGroup.customers.update")

        # Defense: a group must keep at least one administrator.
        admin_count_rows = _rows_of(conn.execute(_COUNT_ADMINS, (group_id,)))
        admin_count = int(admin_count_rows[0][0]) if admin_count_rows else 0
        if admin_count == 0:
            raise TmfApiError(TmfErrorKind.STATE_CONFLICT, reason="Conflict")

        for action in changed_actions:
            write_audit_entry(conn, action=action, target=str(group_id))

    db.transaction(work, provider=deps.get_provider())

    reloaded = _read_group(group_id)
    if reloaded is None:
        raise RuntimeError("updated user group could not be reloaded")
    return TmfResponse(200, apply_fields_one(reloaded, request))


def delete_user_group(request: TmfRequest) -> TmfResponse:
    """``DELETE /userGroup/{id}`` — admin-only; removes child rows then the
    group row and writes the audit row in one OCC-retried transaction."""
    raw_id = path_id(request, "userGroup")
    _authorize_group(_MANAGE_USER_GROUP, _USER_GROUP, resource_id=raw_id)
    group_id = uuid_or_404(raw_id)

    def work(conn: Any) -> None:
        conn.execute(_UPDATE_GROUP_TOUCH, (group_id,))
        rows = _rows_of(conn.execute(_SELECT_GROUP_ID_BY_ID, (group_id,)))
        if not rows:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        conn.execute(_DELETE_ADMINS_BY_GROUP, (group_id,))
        conn.execute(_DELETE_MEMBERS_BY_GROUP, (group_id,))
        conn.execute(_DELETE_CUSTOMERS_BY_GROUP, (group_id,))
        conn.execute(_DELETE_GROUP, (group_id,))
        write_audit_entry(conn, action="userGroup.delete", target=str(group_id))

    db.transaction(work, provider=deps.get_provider())
    return TmfResponse(204, None)


def user_group_business(request: TmfRequest) -> TmfResponse:
    """Dispatch one ``/userGroup`` request to its operation."""
    method = request.method.upper()
    if method in ("POST", "PATCH", "DELETE"):
        require_idempotency_key(request)
    if method == "GET":
        return (
            get_user_group(request)
            if path_id(request, "userGroup")
            else list_user_group(request)
        )
    if method == "POST":
        return create_user_group(request)
    if method == "PATCH":
        return patch_user_group(request)
    if method == "DELETE":
        return delete_user_group(request)
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


handler = tmf_handler(
    user_group_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="userGroup",
    auth=auth_config(),
)
