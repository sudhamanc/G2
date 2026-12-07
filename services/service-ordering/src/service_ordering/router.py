"""The service-ordering Lambda entry point — a single path-dispatching router
(design §5 — task 4.2).

The service-ordering stack (``infra/lib/service-ordering-stack.ts``) wires the
ten contract routes of ``galaxy-dev-service-ordering`` (base path
``/tmf-api/serviceOrderingManagement/v5``) to **one** Lambda whose entry point
is ``service_ordering.router.handler``. This module dispatches by request
method + path segments to the per-route ``tmf_handler`` handlers; each
per-route handler then does its own full ``tmf_handler`` processing
(correlation, parsing, authentication, authorization, idempotency).

Dispatch matches the **first path segment** (``serviceOrder`` /
``decomposition`` / ``cancelServiceOrder`` — robust to the API base path),
then the method and the remaining segments:

| Route                                          | Handler            |
|------------------------------------------------|--------------------|
| ``GET /serviceOrder``                          | ``list``           |
| ``GET``/``PATCH /serviceOrder/{id}``           | ``item``           |
| ``POST /serviceOrder/{id}/fulfillmentStatusReport`` | ``report``  |
| ``POST /serviceOrder/{id}/hold``               | ``hold``           |
| ``POST /serviceOrder/{id}/unhold``             | ``unhold``         |
| ``POST /decomposition``                        | ``decompose``      |
| ``GET /decomposition/{productOrderId}``        | ``decomposition_run`` |
| ``POST /cancelServiceOrder``                   | ``cancel``         |
| ``GET /cancelServiceOrder/{id}``               | ``cancel_item``    |
| anything else                                  | TMF-shaped 404     |

**Correlation boundary (m-0139 lesson):** ``X-Correlation-Id`` is **not**
bounded or rejected here — the delivered ``resolve_correlation_id``
**substitutes** a fresh id for a malformed value (never echoes the raw one),
so the contract deliberately declares no ``maxLength`` on the header.

Authentication is **not** done here: it is required-by-default in every
per-route ``tmf_handler`` (TM-02), so a known route always authenticates (and
mutations authorize) before any work; only a route that matches nothing is
answered directly (404 — it addresses no protected data).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from galaxy_common.observability import new_correlation_id, resolve_correlation_id
from galaxy_common.tmf import TmfApiError, TmfErrorKind, tmf_error_response

from service_ordering import cancellation, decomposition, orders, reports

__all__ = ["handler"]

#: ``(event, context) -> proxy-response`` — the shape of every tmf_handler.
_Handler = Callable[[dict[str, Any], Any], dict[str, Any]]

#: The resource families this router serves.
_FAMILIES = ("serviceOrder", "decomposition", "cancelServiceOrder")


def _extract_path(event: Any) -> str:
    """The API Gateway v2 ``requestContext.http.path`` ("" when absent)."""
    if not isinstance(event, dict):
        return ""
    request_context = event.get("requestContext")
    http = request_context.get("http") if isinstance(request_context, dict) else None
    path = http.get("path") if isinstance(http, dict) else None
    return path if isinstance(path, str) else ""


def _extract_method(event: Any) -> str:
    """The API Gateway v2 ``requestContext.http.method`` ("" when absent)."""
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


def _match_handler(path: str, method: str) -> _Handler | None:
    """The per-route handler for ``(path, method)``, or None when no route."""
    segments = [segment for segment in path.split("/") if segment]
    # The family segment appears after the API base path (robust to the base
    # path, like the product-ordering router).
    family_index = next(
        (index for index, segment in enumerate(segments) if segment in _FAMILIES),
        None,
    )
    if family_index is None:
        return None
    family = segments[family_index]
    rest = segments[family_index + 1 :]

    if family == "cancelServiceOrder":
        if not rest and method == "POST":
            return cancellation.cancel_handler
        if len(rest) == 1 and method == "GET":
            return cancellation.cancel_item_handler
        return None

    if family == "decomposition":
        if not rest and method == "POST":
            return decomposition.decompose_handler
        if len(rest) == 1 and method == "GET":
            return decomposition.decomposition_run_handler
        return None

    # family == "serviceOrder"
    if not rest:
        if method == "GET":
            return orders.list_handler
        return None
    if len(rest) == 1:
        if method in ("GET", "PATCH"):
            return orders.item_handler
        return None
    if len(rest) == 2:
        item_id, action = rest
        if not item_id:
            return None
        if method == "POST" and action == "fulfillmentStatusReport":
            return reports.report_handler
        if method == "POST" and action == "hold":
            return reports.hold_handler
        if method == "POST" and action == "unhold":
            return reports.unhold_handler
        return None
    return None


def _proxy_response(
    status: int, body: dict[str, Any], correlation_id: str
) -> dict[str, Any]:
    """A TMF-shaped proxy response carrying the correlation id (ICA-14:
    lower-cased header keys, one casing convention)."""
    return {
        "statusCode": status,
        "body": json.dumps(body),
        "headers": {
            "content-type": "application/json",
            "x-correlation-id": correlation_id,
        },
    }


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Lambda entry point: dispatch the request to its per-route handler.

    Each per-route handler is a full ``tmf_handler`` (authentication is
    required-by-default), so this router only selects the handler by method +
    path; the handler authenticates, authorizes, parses and executes. A route
    that matches nothing returns a TMF-shaped 404.
    """
    headers = _lowered_headers(event)
    method = _extract_method(event)
    path = _extract_path(event)
    route_handler = _match_handler(path, method)
    if route_handler is None:
        status, body = tmf_error_response(TmfApiError(TmfErrorKind.NOT_FOUND))
        correlation_id = resolve_correlation_id(headers) or new_correlation_id()
        return _proxy_response(status, body, correlation_id)

    return route_handler(event, context)
