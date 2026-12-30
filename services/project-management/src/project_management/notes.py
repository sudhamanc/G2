"""The note domain + handlers (add-project-documents-and-notes — tasks 3.6/4.4;
design › Handlers / D6).

A ``note`` is a Galaxy-custom, **immutable** TMF630-style entity with exactly
one target level: a project, a site of it, or an order of it (at most one of
``siteId`` / ``orderId`` — the same ownership CHECK and belong-to validation as
documents). The author is the authenticated caller's verified JWT sub (never
caller-supplied); there is **no update path** (immutability by construction).

Delete is gated by the in-domain **author-or-unrestricted-admin** check performed
*after* the Cedar ``manageProjectData`` decision (fail closed) — anyone else is
refused with a 403 and the note still exists. Commands carry the principal-scoped
``Idempotency-Key`` (create); delete is keyless (a repeated delete of a gone note
is an honest 404). Each committed command writes exactly one outbox row in the
same transaction; rejected commands publish nothing.
"""

from __future__ import annotations

import uuid
from typing import Any

from galaxy_common import (
    IdempotencySpec,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.auth import Caller, current_caller
from galaxy_common.policy import authorize
from galaxy_common.secrets import SecretLeakError
from pydantic import ValidationError

from project_management import deps, domain, events, reads, repository
from project_management.config import BASE_PATH, auth_config
from project_management.documents import _secret_pattern_field, load_project_and_scope
from project_management.models import NoteCreate

__all__ = [
    "can_delete_note",
    "create_note",
    "create_note_handler",
    "delete_note",
    "delete_note_handler",
    "get_note",
    "get_note_handler",
    "list_note",
    "list_note_handler",
]


def can_delete_note(*, note_author: str, caller: Caller | None) -> bool:
    """The in-domain delete gate (task 3.6): the **author** (the verified
    caller's subject equals the note's author) or an **unrestricted
    administrator** (the delivered ``adminFullAccess`` permit — a user principal
    holding the ``admin`` role). An M2M client is never an admin here."""
    if caller is None:
        return False
    if caller.subject == note_author:
        return True
    return caller.kind == "user" and "admin" in caller.roles


def create_note(request: TmfRequest) -> TmfResponse:
    """``POST /tmf-api/projectManagement/v5/note`` — create an immutable note.
    Author = the verified JWT sub; one transaction (insert + outbox row)."""
    if request.json is None:
        raise domain.invalid_input("a note body is required")
    try:
        body = NoteCreate.model_validate(request.json)
    except ValidationError as exc:
        errors = exc.errors()
        first: Any = errors[0] if errors else {}
        location = ".".join(str(part) for part in first.get("loc", ()))
        raise domain.invalid_input(
            f"{location or 'body'}: {first.get('msg', 'invalid request')}"
        ) from exc
    if not body.text.strip():
        # The spec's "note text is required" scenario (an empty/whitespace text
        # passes the Pydantic min_length but stores nothing meaningful).
        raise domain.invalid_input("text must not be empty")

    project_id, customer, site_uuid, order_uuid, _scope = load_project_and_scope(
        customer_project_id=body.customerProjectId,
        site_id=body.siteId,
        order_id=body.orderId,
    )
    # Cedar manageProjectData (fail closed) — before the write.
    _authorize_manage(project_id, customer)

    actor = _actor()
    note_id = str(uuid.uuid4())

    def work(conn: Any) -> tuple[dict[str, Any], Any]:
        note_row = repository.insert_note(
            conn,
            note_id=note_id,
            text=body.text,
            customer_project_id=project_id,
            site_id=site_uuid,
            order_id=order_uuid,
            author=actor,
        )
        outbox = events.write_note_create_event(
            conn, note_row=note_row, base_path=BASE_PATH
        )
        return note_row, outbox

    try:
        note_row, outbox = db.transaction(work, provider=deps.get_provider())
    except SecretLeakError:
        # The outbox guard fired inside the transaction (the NoteCreateEvent
        # envelope carries the note text): the transaction rolled back —
        # nothing stored, no outbox row — and the rejection is the clean 400
        # naming the offending field (board m-2245 — decision (b)).
        raise domain.secret_pattern_content(
            _secret_pattern_field(("text", body.text))
        ) from None
    events.publish_rows([outbox], provider=deps.get_provider())
    resource = events.note_to_resource(note_row, BASE_PATH)
    return TmfResponse(
        201, resource, headers={"Location": f"{BASE_PATH}/note/{note_id}"}
    )


def _actor() -> str:
    """The authenticated principal's verified ``sub`` — the note author (never
    client input). Fail closed: a missing principal is a 401."""
    caller = current_caller()
    if caller is None:
        from galaxy_common.tmf import TmfApiError, TmfErrorKind

        raise TmfApiError(
            TmfErrorKind.AUTHENTICATION,
            reason="MissingToken",
            message="An authenticated principal is required",
        )
    return caller.subject


def _authorize_manage(project_id: str, target_customer: str) -> None:
    """The per-item ``manageProjectData`` decision (deny → 403 + audit, nothing
    written; VP unavailable → 503 fail closed — D7)."""
    authorize(
        action="manageProjectData",
        resource="ProjectRecord",
        resource_id=project_id,
        target_customer=target_customer,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def list_note(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/note`` — notes for a target, newest
    first (``created_at DESC, id DESC``), paged, ``fields=``."""
    offset, limit = reads.parse_paging(request)
    fields = reads.parse_fields(request, domain.NOTE_FIELDS)
    project_filter = reads.parse_filter(request, "customerProjectId")
    site_filter = reads.parse_filter(request, "siteId")
    order_filter = reads.parse_filter(request, "orderId")
    scope = reads._authorize_collection()
    project_filter, project_ids = reads._subresource_project_ids(
        customer_project_filter=project_filter, scope=scope
    )
    total, rows = db.transaction(
        lambda conn: repository.list_notes(
            conn,
            offset=offset,
            limit=limit,
            customer_project_id=project_filter,
            site_id=site_filter,
            order_id=order_filter,
            project_ids=project_ids,
        ),
        provider=deps.get_provider(),
    )
    items = [events.note_to_resource(row, BASE_PATH) for row in rows]
    items = reads.apply_fields(items, fields, domain.NOTE_REQUIRED)
    return TmfResponse(200, items, headers=reads.page_headers(total, len(items)))


def get_note(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/note/{id}`` — one note."""
    fields = reads.parse_fields(request, domain.NOTE_FIELDS)
    note_id = str(reads.uuid_or_404(reads.path_id(request, "note")))
    row = db.transaction(
        lambda conn: repository.get_note_by_id(conn, note_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise domain.not_found("note", note_id)
    project_id = str(row["customer_project_id"])

    def work(conn: Any) -> str | None:
        return reads._project_customer(conn, project_id)

    customer = db.transaction(work, provider=deps.get_provider())
    if customer is None:  # pragma: no cover — the note's project exists
        raise domain.not_found("customer project", project_id)
    reads.authorize_item(note_id, customer)
    resource = events.note_to_resource(row, BASE_PATH)
    return TmfResponse(
        200, reads.apply_fields_one(resource, fields, domain.NOTE_REQUIRED)
    )


def delete_note(request: TmfRequest) -> TmfResponse:
    """``DELETE /tmf-api/projectManagement/v5/note/{id}`` — author-or-unrestricted-
    admin only (the in-domain check runs **after** the Cedar decision). A
    repeated delete of a gone note is an honest 404."""
    note_id = str(reads.uuid_or_404(reads.path_id(request, "note")))
    # Load the note first — the Cedar decision targets its project's customer.
    row = db.transaction(
        lambda conn: repository.get_note_by_id(conn, note_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise domain.not_found("note", note_id)
    project_id = str(row["customer_project_id"])

    def work(conn: Any) -> str | None:
        return reads._project_customer(conn, project_id)

    customer = db.transaction(work, provider=deps.get_provider())
    if customer is None:  # pragma: no cover — the note's project exists
        raise domain.not_found("customer project", project_id)
    # Cedar manageProjectData (fail closed) before the domain gate.
    _authorize_manage(project_id, customer)
    # The in-domain author-or-unrestricted-admin check (task 3.6).
    if not can_delete_note(note_author=str(row["author"]), caller=current_caller()):
        raise domain.forbidden_note_delete()

    order_id = str(row["order_id"]) if row.get("order_id") else None

    def delete(conn: Any) -> Any:
        deleted = repository.delete_note(conn, note_id)
        if not deleted:  # pragma: no cover — raced away between load and delete
            raise domain.not_found("note", note_id)
        return events.write_note_delete_event(conn, note_id=note_id, order_id=order_id)

    outbox = db.transaction(delete, provider=deps.get_provider())
    events.publish_rows([outbox], provider=deps.get_provider())
    return TmfResponse(204)


# --------------------------------------------------------------------------
# tmf_handler wiring (auth required-by-default; create carries the gateway,
# delete is keyless — a repeated delete of a gone note is honest 404 state)
# --------------------------------------------------------------------------

create_note_handler = tmf_handler(
    create_note,
    idempotency=IdempotencySpec(required=True),
    handler_name="note.create",
    auth=auth_config(),
)
list_note_handler = tmf_handler(list_note, handler_name="note.list", auth=auth_config())
get_note_handler = tmf_handler(get_note, handler_name="note.get", auth=auth_config())
delete_note_handler = tmf_handler(
    delete_note, handler_name="note.delete", auth=auth_config()
)
