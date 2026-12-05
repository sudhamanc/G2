"""The event-hub Lambda entry point — a single path-dispatching router.

The event-hub stack (``infra/lib/event-hub-stack.ts``) wires **all contract
routes** of ``galaxy-dev-event-hub`` (base path ``/tmf-api/event/v4``) to
**one** Lambda whose entry point is ``event_hub.router.handler``. This module
dispatches by request path to the per-resource ``tmf_handler(...)`` handlers;
each per-resource handler then does its own full ``tmf_handler`` processing
(correlation, parsing, authentication, idempotency, and method dispatch to
the operation).

Dispatch matches the **first path segment that equals a resource name**
(``hub``, ``publish``, ``deadLetter``), which is robust to the API base path.
An unknown route is answered with a TMF-shaped ``404`` carrying the request's
correlation id (the delivered ``identity_access.router`` pattern).

Authentication is **not** done here: it is required-by-default in every
per-resource ``tmf_handler`` (TM-02), so a known route always authenticates
and authorizes before any work; only a route that matches no resource is
answered directly (404 — it addresses no protected data).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from galaxy_common.observability import new_correlation_id, resolve_correlation_id
from galaxy_common.tmf import TmfApiError, TmfErrorKind, tmf_error_response

from event_hub import publish, subscriptions

__all__ = ["handler"]

#: ``(event, context) -> proxy-response`` — the shape of every tmf_handler.
_Handler = Callable[[dict[str, Any], Any], dict[str, Any]]

#: Resource family → its per-resource handler. The router dispatches on the
#: first path segment equal to a key here. ``deadLetter`` is wired by the
#: second build dispatch (task 4.1, with ``dead_letters.handler``).
_DISPATCH: dict[str, _Handler] = {
    "hub": subscriptions.handler,
    "publish": publish.handler,
}


def _extract_path(event: Any) -> str:
    """The API Gateway v2 ``requestContext.http.path`` ("" when absent)."""
    if not isinstance(event, dict):
        return ""
    request_context = event.get("requestContext")
    http = request_context.get("http") if isinstance(request_context, dict) else None
    path = http.get("path") if isinstance(http, dict) else None
    return path if isinstance(path, str) else ""


def _match_resource(path: str) -> str | None:
    """The first path segment that names a resource family (None if none)."""
    for segment in path.split("/"):
        if segment and segment in _DISPATCH:
            return segment
    return None


def _not_found(event: Any) -> dict[str, Any]:
    """A TMF-shaped 404 for a route that matches no resource."""
    status, body = tmf_error_response(TmfApiError(TmfErrorKind.NOT_FOUND))
    headers = event.get("headers") if isinstance(event, dict) else None
    lowered = (
        {str(key).lower(): str(value) for key, value in headers.items()}
        if isinstance(headers, dict)
        else {}
    )
    correlation_id = resolve_correlation_id(lowered) or new_correlation_id()
    return {
        "statusCode": status,
        "body": json.dumps(body),
        "headers": {
            # One casing convention (ICA-14): every response header key is
            # lower-cased, matching galaxy_common.handler._shape.
            "content-type": "application/json",
            "x-correlation-id": correlation_id,
        },
    }


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Lambda entry point: dispatch the request to its resource handler.

    Each per-resource handler is a full ``tmf_handler`` (authentication is
    required-by-default), so this router only selects the handler by path; the
    handler authenticates, authorizes, parses and executes. An unknown route
    returns a TMF-shaped 404.
    """
    resource = _match_resource(_extract_path(event))
    if resource is None:
        return _not_found(event)
    return _DISPATCH[resource](event, context)
