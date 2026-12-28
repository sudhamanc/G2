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
from galaxy_common.db import _rows_of, count_from, select_from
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

#: The audit trail projection (canonical column order) and its table — every
#: statement that interpolates them is composed through the validated
#: ``galaxy_common.db`` helpers (design §E.1(a)/(b), ADR-0033).
_AUDIT_COLUMNS: tuple[str, ...] = (
    "id",
    "actor",
    "actor_kind",
    "action",
    "target",
    "outcome",
    "correlation_id",
    "created_at",
)
_AUDIT_TABLE = "identity_audit_entry"
_SELECT_AUDIT = select_from(_AUDIT_COLUMNS, _AUDIT_TABLE)
_SELECT_AUDIT_BY_ID = select_from(_AUDIT_COLUMNS, _AUDIT_TABLE, where=("id = %s",))

# ICA-09: the audit trail is keep-all and grows with every denied request, so
# its list query must not be an unbounded full-table scan. Filters and paging
# are pushed into parameterized SQL (typed actor/action/outcome columns and
# the created_at window use the async indexes of migrations 0010/0011; the
# trail is read newest first). The WHERE clause is composed **only** from
# these fixed condition literals — values are always parameters, never
# interpolated into the statement (§8.4 parameterized SQL only). The fragments
# and the ORDER BY/paging tail are handed to ``count_from`` / ``select_from``,
# which join them inside the helpers (design §E.1(b)).
_AUDIT_CONDITIONS: dict[str, str] = {
    "actor": "actor = %s",
    "action": "action = %s",
    "outcome": "outcome = %s",
    "createdFrom": "created_at >= %s",
    "createdTo": "created_at <= %s",
}
# Fixed evaluation order (independent of the request) so the SQL shape is
# deterministic for a given set of present filters.
_AUDIT_CONDITION_ORDER: tuple[str, ...] = (
    "actor",
    "action",
    "outcome",
    "createdFrom",
    "createdTo",
)
#: Newest first — the trail's read order (an ``order_by_clause`` term).
_AUDIT_ORDER_BY_TERM = "created_at DESC"


def _audit_filter(request: TmfRequest) -> tuple[tuple[str, ...], tuple[Any, ...]]:
    """The ``(where_fragments, params)`` pair for the present query filters.

    The fragments are the fixed :data:`_AUDIT_CONDITIONS` literals in the fixed
    condition order (empty when no filter is present); every value is a
    parameter. :func:`count_from` / :func:`select_from` join the fragments into
    the WHERE clause.
    """
    query = request.query
    values: dict[str, Any] = {}
    actor = query.get("actor")
    if actor:
        values["actor"] = actor
    action = query.get("action")
    if action:
        values["action"] = action
    outcome = query.get("outcome")
    if outcome:
        values["outcome"] = outcome
    created_from = _parse_ts(query.get("createdFrom"))
    if created_from is not None:
        values["createdFrom"] = created_from
    created_to = _parse_ts(query.get("createdTo"))
    if created_to is not None:
        values["createdTo"] = created_to

    conditions = tuple(
        _AUDIT_CONDITIONS[name] for name in _AUDIT_CONDITION_ORDER if name in values
    )
    params = tuple(values[name] for name in _AUDIT_CONDITION_ORDER if name in values)
    return conditions, params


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

    # ICA-09: filtering, newest-first ordering and paging run in parameterized
    # SQL (fixed condition literals; values are parameters) — the keep-all
    # audit trail is never scanned in full. The statements are composed through
    # ``count_from`` / ``select_from`` (design §E.1(b), ADR-0033).
    conditions, filter_params = _audit_filter(request)
    where = conditions or None

    def work(conn: Any) -> tuple[int, list[tuple[Any, ...]]]:
        count_rows = _rows_of(
            conn.execute(count_from(_AUDIT_TABLE, where=where), filter_params)
        )
        total = int(count_rows[0][0]) if count_rows else 0
        rows = _rows_of(
            conn.execute(
                select_from(
                    _AUDIT_COLUMNS,
                    _AUDIT_TABLE,
                    where=where,
                    order_by=(_AUDIT_ORDER_BY_TERM,),
                    limit_offset=True,
                ),
                filter_params + (limit, offset),
            )
        )
        return total, rows

    total, rows = db.transaction(work, provider=deps.get_provider())
    items = [_row_to_audit(row) for row in rows]
    return TmfResponse(
        200, apply_fields(items, request), headers=page_headers(total, len(items))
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
