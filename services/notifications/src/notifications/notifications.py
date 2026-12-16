"""The notifications read side (task 4.2) — the owner-scoped user surface +
the shared TMF630 HTTP helpers (paging, ``fields=`` projection).

**Owner-scoping is structural (V-1/V-2):** every query carries
``recipient_user_id = <verified token subject>`` — the recipient is bound
from the authenticated caller's ``sub`` (``galaxy_common.auth.current_caller``),
**never** from a header or body field. A filter naming another user can only
ever return the caller's own rows — this endpoint is also the
``list_my_notifications`` MCP tool mapping (design › MCP and agents: the
spec's scenarios hold by construction).

- ``GET /notification`` — newest first, ``unread``/``category``/``orderId``
  filters, paging headers; only ``in-app`` rows (the email channel is a
  delivery record, surfaced on the in-app row's ``emailDelivery`` summary);
- ``GET /notification/unreadCount`` — the owner-keyed aggregate;
- ``GET /notification/{id}`` — a foreign id is a 404 ``NotFound``
  indistinguishable from missing, no content (the single statement carries
  the recipient in the WHERE clause — no select-then-check TOCTOU);
- ``POST /notification/{id}/read`` — idempotent state set: an already-``read``
  row publishes no event and changes nothing; the
  ``NotificationStateChangeEvent`` outbox row is written in the **same**
  transaction on transition; no ``Idempotency-Key`` (idempotent-by-state,
  the documented §8.2 scoping).
"""

from __future__ import annotations

import re
from typing import Any

from galaxy_common import TmfRequest, TmfResponse
from galaxy_common.auth import current_caller
from galaxy_common.db import transaction
from galaxy_common.handler import tmf_handler
from galaxy_common.observability import setup_observability
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from notifications import config, deps, events, repository

__all__ = [
    "apply_fields",
    "get_notification_handler",
    "iso_timestamp",
    "list_notification_handler",
    "mark_notification_read_handler",
    "paging_headers",
    "parse_fields",
    "parse_paging",
    "unread_count_handler",
]

_observability = setup_observability()
_logger = _observability.logger


def iso_timestamp(value: Any) -> str | None:
    """Serialize a timestamp column to the contract's date-time string."""
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


#: TMF630 identity fields always present under ``fields=`` selection.
_IDENTITY_FIELDS = frozenset({"id", "href", "@type", "@baseType", "@schemaLocation"})

#: The paging bounds (contract › Limit: minimum 1, maximum 1000).
_MAX_LIMIT = 1000

_CATEGORIES = frozenset(
    {"jeopardy", "milestone-reached", "po-sent", "task-due", "overdue", "at-risk"}
)

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

#: The ``fields=`` allow-list per resource (an unknown attribute is a 400
#: ``InvalidFieldSelection`` — selection never reaches SQL).
NOTIFICATION_FIELDS = frozenset(
    {
        "id",
        "category",
        "severity",
        "title",
        "body",
        "ruleId",
        "ruleName",
        "orderId",
        "projectId",
        "taskRef",
        "sourceEventId",
        "correlationId",
        "recipientUserId",
        "channel",
        "state",
        "emailDelivery",
        "createdDate",
        "readDate",
        "lastUpdated",
    }
)


# --------------------------------------------------------------------------
# Shared TMF630 helpers (the project-management reads.py pattern)
# --------------------------------------------------------------------------


def parse_paging(request: TmfRequest) -> tuple[int, int]:
    """``offset``/``limit`` — validated against the contract bounds (an
    out-of-bounds value is a 400, never silently clamped)."""
    offset_raw = request.query.get("offset")
    limit_raw = request.query.get("limit")
    offset = 0
    limit = 50
    if offset_raw is not None:
        try:
            offset = int(offset_raw)
        except ValueError:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidValue",
                message="offset must be an integer",
            ) from None
        if offset < 0:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidValue",
                message="offset must be >= 0",
            )
    if limit_raw is not None:
        try:
            limit = int(limit_raw)
        except ValueError:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidValue",
                message="limit must be an integer",
            ) from None
        if limit < 1 or limit > _MAX_LIMIT:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidValue",
                message=f"limit must be between 1 and {_MAX_LIMIT}",
            )
    return offset, limit


def parse_fields(request: TmfRequest, allowed: frozenset[str]) -> set[str] | None:
    """The ``fields=`` selection, validated against the allow-list (an
    unknown attribute is a 400 ``InvalidFieldSelection`` — it never reaches
    SQL)."""
    fields_raw = request.query.get("fields")
    if not fields_raw:
        return None
    selected = {field.strip() for field in fields_raw.split(",") if field.strip()}
    unknown = sorted(selected - allowed - set(_IDENTITY_FIELDS))
    if unknown:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidFieldSelection",
            message=f"Unknown fields attribute '{unknown[0]}'",
        )
    return selected


def apply_fields(
    items: list[dict[str, Any]],
    fields: set[str] | None,
    required: frozenset[str],
) -> list[dict[str, Any]]:
    """``fields=`` attribute selection over a collection (post-query). The
    identity fields and the resource's contract ``required`` attributes are
    always kept."""
    if fields is None:
        return items
    keep = set(_IDENTITY_FIELDS) | set(required) | fields
    return [
        {key: value for key, value in item.items() if key in keep} for item in items
    ]


def paging_headers(total: int, returned: int) -> dict[str, str]:
    """The TMF630 paging headers."""
    return {"X-Total-Count": str(total), "X-Result-Count": str(returned)}


def _caller_subject() -> str:
    """The verified token subject — the ONLY source of the recipient (V-1:
    never a header or body field)."""
    caller = current_caller()
    if caller is None:  # pragma: no cover — tmf_handler authenticates first
        raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="Unauthorized")
    return caller.subject


def _notification_response(
    row: dict[str, Any], sibling: dict[str, Any] | None
) -> dict[str, Any]:
    """The row → the contract's ``Notification`` resource dict (the
    ``emailDelivery`` summary rides the sibling email-channel row)."""
    task_ref: dict[str, Any] | None = None
    if row.get("task_id") is not None:
        task_ref = {
            "id": row["task_id"],
            "title": row.get("task_title"),
            "dueDate": iso_timestamp(row.get("task_due_date")),
        }
    email_delivery: dict[str, Any] | None = None
    if sibling is not None and sibling.get("delivery_state") is not None:
        email_delivery = {
            "state": sibling["delivery_state"],
            "lastError": sibling.get("delivery_last_error"),
            "updatedAt": iso_timestamp(sibling.get("delivery_updated_at")),
        }
    notification_id = str(row["id"])
    return {
        "id": notification_id,
        "href": f"{config.BASE_PATH}/notification/{notification_id}",
        "@type": "Notification",
        "category": row["category"],
        "severity": row["severity"],
        "title": row["title"],
        "body": row["body"],
        "ruleId": row["rule_id"],
        "ruleName": row.get("rule_name"),
        "orderId": row.get("order_id"),
        "projectId": row.get("project_id"),
        "taskRef": task_ref,
        "sourceEventId": row["source_event_id"],
        "correlationId": row["correlation_id"],
        "recipientUserId": row["recipient_user_id"],
        "channel": "in-app",
        "state": row["state"],
        "emailDelivery": email_delivery,
        "createdDate": iso_timestamp(row.get("created_at")),
        "readDate": iso_timestamp(row.get("read_at")),
        "lastUpdated": iso_timestamp(row.get("updated_at")),
    }


_NOTIFICATION_REQUIRED = frozenset(
    {
        "category",
        "severity",
        "title",
        "body",
        "ruleId",
        "sourceEventId",
        "correlationId",
        "recipientUserId",
        "channel",
        "state",
        "createdDate",
        "lastUpdated",
    }
)


# --------------------------------------------------------------------------
# The read-side cores
# --------------------------------------------------------------------------


def list_notifications(request: TmfRequest) -> TmfResponse:
    """``GET /notification`` — the calling user's own notifications, newest
    first."""
    recipient = _caller_subject()
    offset, limit = parse_paging(request)
    fields = parse_fields(request, NOTIFICATION_FIELDS)

    unread: bool | None = None
    unread_raw = request.query.get("unread")
    if unread_raw is not None:
        if unread_raw == "true":
            unread = True
        elif unread_raw == "false":
            unread = False
        else:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidValue",
                message="unread must be true or false",
            )
    category = request.query.get("category")
    if category is not None and category not in _CATEGORIES:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidValue",
            message=f"unknown category '{category}'",
        )
    order_id = request.query.get("orderId")
    if order_id is not None and not order_id:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidValue",
            message="orderId must be non-empty",
        )

    def work(conn: Any) -> tuple[list[dict[str, Any]], int]:
        return repository.list_notifications(
            conn,
            recipient,
            unread=unread,
            category=category,
            order_id=order_id,
            offset=offset,
            limit=limit,
        )

    rows, total = transaction(work, provider=deps.get_provider())
    items: list[dict[str, Any]] = []
    for row in rows:

        def sibling_work(conn: Any, row: dict[str, Any] = row) -> dict[str, Any] | None:
            return repository.get_email_sibling(
                conn, str(row["source_event_id"]), recipient
            )

        sibling = transaction(sibling_work, provider=deps.get_provider())
        items.append(_notification_response(row, sibling))
    items = apply_fields(items, fields, _NOTIFICATION_REQUIRED)
    return TmfResponse(
        status=200, body=items, headers=paging_headers(total, len(items))
    )


def unread_count(request: TmfRequest) -> TmfResponse:
    """``GET /notification/unreadCount`` — the owner-keyed aggregate."""
    recipient = _caller_subject()

    def work(conn: Any) -> int:
        return repository.count_unread(conn, recipient)

    count = transaction(work, provider=deps.get_provider())
    return TmfResponse(
        status=200, body={"@type": "NotificationUnreadCount", "unreadCount": count}
    )


def get_notification(request: TmfRequest, notification_id: str) -> TmfResponse:
    """``GET /notification/{id}`` — a foreign id is a 404 indistinguishable
    from missing (no content of the other user's row)."""
    recipient = _caller_subject()
    if not _UUID_RE.match(notification_id):
        raise TmfApiError(
            TmfErrorKind.VALIDATION, reason="InvalidValue", message="id must be a UUID"
        )
    fields = parse_fields(request, NOTIFICATION_FIELDS)

    def work(conn: Any) -> dict[str, Any] | None:
        row = repository.get_notification(conn, notification_id, recipient)
        if row is None:
            return None
        sibling = repository.get_email_sibling(
            conn, str(row["source_event_id"]), recipient
        )
        return {"row": row, "sibling": sibling}

    found = transaction(work, provider=deps.get_provider())
    if found is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND, message="Notification not found")
    item = _notification_response(found["row"], found["sibling"])
    item = apply_fields([item], fields, _NOTIFICATION_REQUIRED)[0]
    return TmfResponse(status=200, body=item)


def mark_read(request: TmfRequest, notification_id: str) -> TmfResponse:
    """``POST /notification/{id}/read`` — the idempotent state set.

    The transition (``unread → read``) and the ``NotificationStateChangeEvent``
    outbox row commit in ONE transaction; an already-``read`` row publishes
    nothing and changes nothing (the second call returns the same result); a
    foreign id is a 404 with nothing marked.
    """
    recipient = _caller_subject()
    if not _UUID_RE.match(notification_id):
        raise TmfApiError(
            TmfErrorKind.VALIDATION, reason="InvalidValue", message="id must be a UUID"
        )

    def work(conn: Any) -> dict[str, Any] | None:
        transitioned = repository.mark_read(conn, notification_id, recipient)
        if transitioned:
            from datetime import UTC, datetime

            events.write_state_change(
                conn,
                notification_id,
                {"state": "read", "readDate": datetime.now(UTC).isoformat()},
                correlation_id=_request_correlation_id(request),
            )
        row = repository.get_notification(conn, notification_id, recipient)
        if row is None:
            return None
        sibling = repository.get_email_sibling(
            conn, str(row["source_event_id"]), recipient
        )
        return {"row": row, "sibling": sibling}

    found = transaction(work, provider=deps.get_provider())
    if found is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND, message="Notification not found")
    item = _notification_response(found["row"], found["sibling"])
    return TmfResponse(status=200, body=item)


def _request_correlation_id(request: TmfRequest) -> str:
    from galaxy_common.observability import get_correlation

    correlation = get_correlation()
    if correlation is not None:
        return correlation.correlation_id
    return request.headers.get("x-correlation-id", "")


# --------------------------------------------------------------------------
# The tmf_handler-wrapped routes
# --------------------------------------------------------------------------


def _list_request(request: TmfRequest) -> TmfResponse:
    return list_notifications(request)


def _unread_request(request: TmfRequest) -> TmfResponse:
    return unread_count(request)


def _get_request(request: TmfRequest) -> TmfResponse:
    return get_notification(request, request.path.rsplit("/", 1)[-1])


def _mark_read_request(request: TmfRequest) -> TmfResponse:
    path = request.path.rsplit("/", 2)
    notification_id = path[-2] if len(path) >= 2 and path[-1] == "read" else path[-1]
    return mark_read(request, notification_id)


list_notification_handler = tmf_handler(
    _list_request, auth=config.auth_config(), handler_name="notification.list"
)

unread_count_handler = tmf_handler(
    _unread_request, auth=config.auth_config(), handler_name="notification.unreadCount"
)

get_notification_handler = tmf_handler(
    _get_request, auth=config.auth_config(), handler_name="notification.get"
)

#: No ``IdempotencySpec`` — mark-read is idempotent by state (the documented
#: §8.2 scoping; the contract carries no ``Idempotency-Key`` on this op).
mark_notification_read_handler = tmf_handler(
    _mark_read_request, auth=config.auth_config(), handler_name="notification.markRead"
)
