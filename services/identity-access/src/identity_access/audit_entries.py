"""``auditEntry`` handler (task 4.5) — admin-readable audit trail.

Operations (contract › /auditEntry): ``listAuditEntry``, ``getAuditEntry``.
**Admin-only** — enforced by the Cedar admin policy (``readAudit`` on
``AuditEntry``): a non-admin caller is rejected with a TMF-shaped 403 and no
entries are returned. Queryable by ``actor``/``action``/``outcome`` and a
``createdFrom``/``createdTo`` window, **newest first**. Append-only by
convention — there is no update/delete surface (the design records the T-15
limitation: the shared DSQL role can write/delete; an insert-only DB user is a
later hardening item).

Denied/failed entries are written by :func:`galaxy_common.policy.authorize`
(the decision helper), not here.
"""

from __future__ import annotations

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
from identity_access.config import auth_config
from identity_access.tmf_helpers import (
    apply_fields,
    apply_fields_one,
    page_headers,
    parse_paging,
    path_id,
    resource,
    uuid_or_404,
    validate_datetime_param,
    validate_enum_param,
)

__all__ = ["audit_entry_business", "handler"]

_READ_AUDIT = "readAudit"
_AUDIT_RESOURCE = "AuditEntry"

_SELECT_AUDIT = (
    "SELECT id, actor, actor_kind, action, target, outcome, correlation_id, "
    "created_at FROM identity_audit_entry"
)
_SELECT_ALL_AUDIT = _SELECT_AUDIT
_SELECT_AUDIT_BY_ID = _SELECT_AUDIT + " WHERE id = %s"


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def _row_to_audit(row: tuple[Any, ...]) -> dict[str, Any]:
    return resource(
        "AuditEntry",
        str(row[0]),
        actor=row[1],
        actorKind=row[2],
        action=row[3],
        target=row[4],
        outcome=row[5],
        correlationId=row[6],
        createdAt=_iso(row[7]),
    )


def _authorize() -> None:
    # Admin-only via the Cedar admin policy (readAudit); a non-admin is denied.
    authorize(
        action=_READ_AUDIT,
        resource=_AUDIT_RESOURCE,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def list_audit_entry(request: TmfRequest) -> TmfResponse:
    _authorize()
    offset, limit = parse_paging(request)
    # Contract validation (build-1 / D-2): `outcome` is an enum and
    # `createdFrom`/`createdTo` are date-time; an invalid, empty or malformed
    # value is a schema violation → 400.
    validate_enum_param(request.query, "outcome", ("success", "denied", "failed"))
    validate_datetime_param(request.query, "createdFrom")
    validate_datetime_param(request.query, "createdTo")
    actor = request.query.get("actor")
    action = request.query.get("action")
    outcome = request.query.get("outcome")
    created_from = _parse_ts(request.query.get("createdFrom"))
    created_to = _parse_ts(request.query.get("createdTo"))

    def work(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_ALL_AUDIT))

    rows = db.transaction(work, provider=deps.get_provider())
    items = [_row_to_audit(row) for row in rows]

    if actor:
        items = [item for item in items if item["actor"] == actor]
    if action:
        items = [item for item in items if item["action"] == action]
    if outcome:
        items = [item for item in items if item["outcome"] == outcome]
    if created_from is not None or created_to is not None:
        filtered: list[dict[str, Any]] = []
        for item in items:
            ts = _parse_ts(item.get("createdAt"))
            if ts is None:
                continue
            if created_from is not None and ts < created_from:
                continue
            if created_to is not None and ts > created_to:
                continue
            filtered.append(item)
        items = filtered

    # Newest first.
    items.sort(
        key=lambda item: _parse_ts(item.get("createdAt")) or datetime.min, reverse=True
    )

    total = len(items)
    page = items[offset : offset + limit]
    return TmfResponse(
        200, apply_fields(page, request), headers=page_headers(total, len(page))
    )


def get_audit_entry(request: TmfRequest) -> TmfResponse:
    _authorize()
    entry_id = uuid_or_404(path_id(request, "auditEntry"))

    def work(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_AUDIT_BY_ID, (entry_id,)))

    rows = db.transaction(work, provider=deps.get_provider())
    if not rows:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(200, apply_fields_one(_row_to_audit(rows[0]), request))


def audit_entry_business(request: TmfRequest) -> TmfResponse:
    """Dispatch one ``/auditEntry`` request to its operation (reads only)."""
    if request.method.upper() == "GET":
        return (
            get_audit_entry(request)
            if path_id(request, "auditEntry")
            else list_audit_entry(request)
        )
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


handler = tmf_handler(
    audit_entry_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="auditEntry",
    auth=auth_config(),
)
