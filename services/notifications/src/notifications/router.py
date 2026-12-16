"""The notifications Lambda entry point — a single path-dispatching router
(task 4.1; design › Handlers).

The notifications stack (``infra/lib/notifications-stack.ts``) wires the
contract routes of ``galaxy-dev-notifications`` (the base path
``/tmf-api/notificationManagement/v1``) to **one** Lambda whose entry point
is ``notifications.router.handler``. This module dispatches by base path
then resource + method, to the per-route ``tmf_handler`` handlers; each
per-route handler then does its own full ``tmf_handler`` processing
(correlation, parsing, authentication, authorization, idempotency).

| Route                                              | Handler                    | Authorization |
|----------------------------------------------------|----------------------------|---------------|
| ``GET /notificationRule``                          | ``rules.list``            | ``manageNotificationRules`` |
| ``POST /notificationRule``                         | ``rules.create``          | ``manageNotificationRules`` + Idempotency-Key |
| ``GET /notificationRule/{id}``                     | ``rules.read``            | ``manageNotificationRules`` |
| ``PATCH /notificationRule/{id}``                   | ``rules.patch``           | ``manageNotificationRules`` + Idempotency-Key |
| ``GET /notification``                              | ``notifications.list``    | none (owner-scoped by construction) |
| ``GET /notification/unreadCount``                  | ``notifications.unread``  | none (literal path wins over ``{id}``) |
| ``GET /notification/{id}``                         | ``notifications.get``     | none (foreign id → 404) |
| ``POST /notification/{id}/read``                   | ``notifications.read``    | none (idempotent by state; no key) |
| ``GET /notificationDelivery``                      | ``ops.deliveries``        | ``operateNotifications`` |
| ``POST /notificationDelivery/{id}/resend``         | ``ops.resend``            | ``operateNotifications`` + Idempotency-Key |
| ``GET /notificationUnresolvedResolution``          | ``ops.unresolved``        | ``operateNotifications`` |
| ``POST /deadlineSweep``                            | ``ops.sweep``             | ``operateNotifications`` + Idempotency-Key; 429 overlap guard |
| anything else                                      | TMF-shaped 404            | — |

**Handler-side auth:** Cognito JWT on every route (401 TMF ``Error`` without
/with an invalid token — required-by-default in every per-route
``tmf_handler``, TM-02); Cedar **fail closed** via the delivered policy
helper — VP unavailable → 503 ``PolicyServiceUnavailable`` (never 403, never
open). The user endpoints (list/get/unreadCount/mark-read) carry **no
policy** — the recipient is the token subject (structural scoping).
``X-Correlation-Id`` resolution happens at the boundary (the handler
factory); ``fields=`` is a post-query projection (an unknown attribute is a
400, never reaches SQL).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

from galaxy_common.observability import new_correlation_id, resolve_correlation_id
from galaxy_common.tmf import TmfApiError, TmfErrorKind, tmf_error_response

from notifications import notifications, ops, rules

__all__ = ["handler"]

#: ``(event, context) -> proxy-response`` — the shape of every tmf_handler.
_Handler = Callable[[dict[str, Any], Any], dict[str, Any]]

#: The base-path segment this router serves.
_BASE_PATH = "notificationManagement"

#: The API version segment (``v1``) — skipped when matching the resource
#: segments.
_VERSION_RE = re.compile(r"^v\d+$")

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _extract_path(event: Any) -> str:
    if not isinstance(event, dict):
        return ""
    request_context = event.get("requestContext")
    http = request_context.get("http") if isinstance(request_context, dict) else None
    path = http.get("path") if isinstance(http, dict) else None
    return path if isinstance(path, str) else ""


def _extract_method(event: Any) -> str:
    if not isinstance(event, dict):
        return ""
    request_context = event.get("requestContext")
    http = request_context.get("http") if isinstance(request_context, dict) else None
    method = http.get("method") if isinstance(http, dict) else None
    return str(method).upper() if isinstance(method, str) else ""


def _lowered_headers(event: Any) -> dict[str, str]:
    raw = event.get("headers") if isinstance(event, dict) else None
    if not isinstance(raw, dict):
        return {}
    return {str(key).lower(): str(value) for key, value in raw.items()}


def _tmf_404() -> dict[str, Any]:
    """The TMF-shaped 404 for an unknown route (it addresses no protected
    data)."""
    exc = TmfApiError(TmfErrorKind.NOT_FOUND, message="Not found")
    status, body = tmf_error_response(exc)
    return {"statusCode": status, "body": json.dumps(body), "headers": {}}


def _match_handler(path: str, method: str) -> _Handler | None:
    """The per-route handler for ``(path, method)``, or None when no route."""
    segments = [segment for segment in path.split("/") if segment]
    if _BASE_PATH not in segments:
        return None
    index = segments.index(_BASE_PATH)
    rest = segments[index + 1 :]
    if rest and _VERSION_RE.match(rest[0]):
        rest = rest[1:]  # skip the API version segment (v1)
    if not rest:
        return None
    resource, *tail = rest

    if resource == "notificationRule":
        if not tail and method == "GET":
            return rules.list_notification_rule_handler
        if not tail and method == "POST":
            return rules.create_notification_rule_handler
        if len(tail) == 1 and _UUID_RE.match(tail[0]) and method == "GET":
            return rules.retrieve_notification_rule_handler
        if len(tail) == 1 and _UUID_RE.match(tail[0]) and method == "PATCH":
            return rules.patch_notification_rule_handler
        return None
    if resource == "notification":
        if not tail and method == "GET":
            return notifications.list_notification_handler
        if len(tail) == 1 and tail[0] == "unreadCount" and method == "GET":
            # The literal path always wins over /notification/{id}.
            return notifications.unread_count_handler
        if len(tail) == 1 and _UUID_RE.match(tail[0]) and method == "GET":
            return notifications.get_notification_handler
        if (
            len(tail) == 2
            and tail[1] == "read"
            and _UUID_RE.match(tail[0])
            and method == "POST"
        ):
            return notifications.mark_notification_read_handler
        return None
    if resource == "notificationDelivery":
        if not tail and method == "GET":
            return ops.list_notification_delivery_handler
        if (
            len(tail) == 2
            and tail[1] == "resend"
            and _UUID_RE.match(tail[0])
            and method == "POST"
        ):
            return ops.resend_notification_delivery_handler
        return None
    if resource == "notificationUnresolvedResolution":
        if not tail and method == "GET":
            return ops.list_notification_unresolved_resolution_handler
        return None
    if resource == "deadlineSweep":
        if not tail and method == "POST":
            return ops.trigger_deadline_sweep_handler
        return None
    return None


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Lambda entry point: dispatch the request to its per-route handler.

    Each per-route handler is a full ``tmf_handler`` (authentication is
    required-by-default), so a known route always authenticates before any
    work. Only an unmatched route is answered here — a TMF-shaped 404 (it
    addresses no protected data).
    """
    path = _extract_path(event)
    method = _extract_method(event)
    route_handler = _match_handler(path, method)
    if route_handler is None:
        # The 404 still carries the request's correlation id (the boundary
        # resolution — m-0139 lesson: never echo a malformed raw value).
        headers = _lowered_headers(event)
        correlation_id = resolve_correlation_id(headers) or new_correlation_id()
        response = _tmf_404()
        response["headers"] = {
            **(response.get("headers") or {}),
            "x-correlation-id": correlation_id,
            "content-type": "application/json",
        }
        return response
    return route_handler(event, context)
