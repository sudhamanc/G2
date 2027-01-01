"""The identity-access Lambda entry point — a single path-dispatching router.

The identity stack (``infra/lib/identity-stack.ts``) wires **all 15 contract
routes** of ``galaxy-dev-identity`` (base path
``/tmf-api/identityAccessManagement/v1``) to **one** Lambda whose entry point
is ``identity_access.router.handler``. This module dispatches by request path
to the per-resource ``tmf_handler(..., auth=AuthConfig(...))`` handlers; each
per-resource handler then does its own full ``tmf_handler`` processing
(correlation, parsing, authentication, idempotency, and method dispatch to the
operation).

Dispatch matches the **first path segment that equals a resource name**, which
is robust to the API base path (the base segments are never resource names) and
disambiguates ``demoCustomer`` from ``demoCustomerRecord``, and ``user`` from
``userGroup``, ``userGroupMember`` and ``userGroupAuthority`` (exact segment
match, no ordering dependency). An unknown route is answered with a TMF-shaped
``404`` carrying the request's correlation id.

Authentication is **not** done here: it is required-by-default in every
per-resource ``tmf_handler`` (TM-02), so a known route always authenticates and
authorizes before any work; only a route that matches no resource is answered
directly (404 — it addresses no protected data).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from galaxy_common.observability import new_correlation_id, resolve_correlation_id
from galaxy_common.tmf import TmfApiError, TmfErrorKind, tmf_error_response

from identity_access import (
    assignments,
    audit_entries,
    demo,
    group_authority,
    group_members,
    groups,
    program_assignments,
    roles,
    user_roles,
    users,
)

__all__ = ["handler"]

#: ``(event, context) -> proxy-response`` — the shape of every tmf_handler.
_Handler = Callable[[dict[str, Any], Any], dict[str, Any]]

#: Resource family → its per-resource handler. The router dispatches on the
#: first path segment equal to a key here.
_DISPATCH: dict[str, _Handler] = {
    "role": roles.handler,
    "userRole": user_roles.handler,
    "user": users.handler,
    "userGroup": groups.handler,
    "userGroupMember": group_members.handler,
    "userGroupAuthority": group_authority.handler,
    "customerAssignment": assignments.handler,
    "programAssignment": program_assignments.handler,
    "auditEntry": audit_entries.handler,
    "demoCustomer": demo.handler,
    "demoCustomerRecord": demo.demo_customer_record_handler,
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
