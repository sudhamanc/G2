"""``customerAssignment`` handler (task 4.4) — PM-to-customer assignments.

Operations (contract › /customerAssignment): ``listCustomerAssignment``,
``createCustomerAssignment``, ``getCustomerAssignment``,
``deleteCustomerAssignment``. An assignment writes
``identity_customer_assignment`` (the Cedar scoping source of truth) with the
audit entry in the same DSQL transaction; a change takes effect for the very
next policy decision (the decision helper reads assignments at decision time —
no sync, no redeploy). The assignment target is validated against
``identity_demo_customer`` (unknown → 400). Commands are idempotent; every
operation is decided by the policy service (``manageIdentity``).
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

__all__ = ["CustomerAssignmentCreate", "assignment_business", "handler"]

_MANAGE_IDENTITY = "manageIdentity"
_IDENTITY_RESOURCE = "IdentityResource"

_SELECT_ASSIGNMENT = (
    "SELECT id, user_id, customer_key, assigned_at FROM identity_customer_assignment"
)
_SELECT_ALL_ASSIGNMENTS = _SELECT_ASSIGNMENT
_SELECT_ASSIGNMENT_BY_ID = _SELECT_ASSIGNMENT + " WHERE id = %s"
_SELECT_ASSIGNMENTS_BY_USER = _SELECT_ASSIGNMENT + " WHERE user_id = %s"
_INSERT_ASSIGNMENT = (
    "INSERT INTO identity_customer_assignment (id, user_id, customer_key) "
    "VALUES (%s, %s, %s)"
)
_DELETE_ASSIGNMENT = "DELETE FROM identity_customer_assignment WHERE id = %s"
_SELECT_CUSTOMER = (
    "SELECT customer_key FROM identity_demo_customer WHERE customer_key = %s"
)


class _Reference(BaseModel):
    """A TMF-style reference (at least one of ``id``/``href``)."""

    id: str | None = None
    href: str | None = None


class CustomerAssignmentCreate(BaseModel):
    """The ``CustomerAssignmentCreate`` request body (contract)."""

    user: _Reference
    customer: _Reference


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _row_to_assignment(row: tuple[Any, ...]) -> dict[str, Any]:
    return resource(
        "CustomerAssignment",
        str(row[0]),
        user={"id": str(row[1])},
        customer={"id": str(row[2])},
        assignedAt=_iso(row[3]),
    )


def _authorize() -> None:
    authorize(
        action=_MANAGE_IDENTITY,
        resource=_IDENTITY_RESOURCE,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def list_assignment(request: TmfRequest) -> TmfResponse:
    _authorize()
    offset, limit = parse_paging(request)
    user_filter = request.query.get("user")
    customer_filter = request.query.get("customer")

    def work(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_ALL_ASSIGNMENTS))

    rows = db.transaction(work, provider=deps.get_provider())
    items = [_row_to_assignment(row) for row in rows]
    if user_filter:
        items = [item for item in items if item["user"]["id"] == user_filter]
    if customer_filter:
        items = [item for item in items if item["customer"]["id"] == customer_filter]
    total = len(items)
    page = items[offset : offset + limit]
    return TmfResponse(
        200, apply_fields(page, request), headers=page_headers(total, len(page))
    )


def get_assignment(request: TmfRequest) -> TmfResponse:
    _authorize()
    assignment_id = uuid_or_404(path_id(request, "customerAssignment"))

    def work(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_ASSIGNMENT_BY_ID, (assignment_id,)))

    rows = db.transaction(work, provider=deps.get_provider())
    if not rows:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(200, apply_fields_one(_row_to_assignment(rows[0]), request))


def create_assignment(request: TmfRequest) -> TmfResponse:
    _authorize()
    try:
        body = CustomerAssignmentCreate.model_validate(request.json)
    except ValidationError as exc:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput") from exc
    # The customer key is a required non-empty reference (TM-04: an empty key
    # is rejected at the boundary, never looked up or stored — the order-scope
    # fallback relies on no assignment carrying "").
    if body.user.id is None or not body.customer.id:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")

    user_sub = body.user.id
    customer_key = body.customer.id

    # The target customer must exist (unknown → 400, no assignment created).
    def load_customer(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_CUSTOMER, (customer_key,)))

    if not db.transaction(load_customer, provider=deps.get_provider()):
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")

    # Duplicate assignment (user, customer) → 409.
    def load_existing(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_ASSIGNMENTS_BY_USER, (user_sub,)))

    existing = db.transaction(load_existing, provider=deps.get_provider())
    if any(str(row[2]) == customer_key for row in existing):
        raise TmfApiError(TmfErrorKind.STATE_CONFLICT, reason="Conflict")

    new_id = uuid.uuid4()

    def work(conn: Any) -> None:
        conn.execute(_INSERT_ASSIGNMENT, (new_id, user_sub, customer_key))
        write_audit_entry(conn, action="assignment.create", target=str(new_id))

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
    assignment_id = uuid_or_404(path_id(request, "customerAssignment"))

    def load(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_ASSIGNMENT_BY_ID, (assignment_id,)))

    rows = db.transaction(load, provider=deps.get_provider())
    if not rows:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)

    def work(conn: Any) -> None:
        conn.execute(_DELETE_ASSIGNMENT, (assignment_id,))
        write_audit_entry(conn, action="assignment.delete", target=str(assignment_id))

    db.transaction(work, provider=deps.get_provider())
    return TmfResponse(204, None)


def assignment_business(request: TmfRequest) -> TmfResponse:
    """Dispatch one ``/customerAssignment`` request to its operation."""
    method = request.method.upper()
    if method in ("POST", "PATCH", "DELETE"):
        require_idempotency_key(request)
    if method == "GET":
        return (
            get_assignment(request)
            if path_id(request, "customerAssignment")
            else list_assignment(request)
        )
    if method == "POST":
        return create_assignment(request)
    if method == "DELETE":
        return delete_assignment(request)
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


handler = tmf_handler(
    assignment_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="customerAssignment",
    auth=auth_config(),
)
