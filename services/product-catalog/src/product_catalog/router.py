"""The product-catalog Lambda entry point — a single path-dispatching router.

The product-catalog stack (``infra/lib/product-catalog-stack.ts``) wires the
six contract routes of ``galaxy-dev-product-catalog`` (base path
``/tmf-api/productCatalogManagement/v5``) to **one** Lambda whose entry point
is ``product_catalog.router.handler``. This module dispatches by request method
+ path segments to the per-route ``tmf_handler`` handlers; each per-route
handler then does its own full ``tmf_handler`` processing (correlation,
parsing, authentication, authorization, idempotency).

Dispatch matches the **first path segment that equals ``productSpecification``
or ``referenceData``** (robust to the API base path), then the method and the
remaining segments:

| Route                                        | Handler        |
|----------------------------------------------|----------------|
| ``GET /productSpecification``                | ``list``       |
| ``POST /productSpecification``               | ``create``     |
| ``GET``/``PATCH``/``DELETE /productSpecification/{id}`` | ``item`` |
| ``POST /productSpecification/{id}/serviceLink`` | ``service_link`` |
| ``GET /referenceData``                       | ``referenceData.list`` |
| ``POST /referenceData``                      | ``referenceData.create`` |
| ``GET``/``PATCH /referenceData/{id}``        | ``referenceData.item`` |
| anything else                                | TMF-shaped 404 |

``referenceData`` has **no DELETE route** (retire-never-delete is structural —
add-reference-data-management, ADR-0021 decision 2): a ``DELETE``/``PUT`` or
any other method on ``/referenceData[/{id}]`` matches nothing and answers the
delivered TMF 404 (threat-model T-4 / V-1).

**Request-boundary validation (TM-03):** ``X-Correlation-Id`` is bounded at
**128 characters** — a longer value is rejected with a TMF 400 ``InvalidInput``
before dispatch, because the value flows into logs, audit entries and the
event's ``correlationid`` extension; a caller must not be able to bloat every
log line and envelope. The contract parameter carries ``maxLength: 128``.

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

from product_catalog import audit, promotions, reference_data, specifications

__all__ = ["handler"]

#: ``(event, context) -> proxy-response`` — the shape of every tmf_handler.
_Handler = Callable[[dict[str, Any], Any], dict[str, Any]]

#: TM-03: the inbound ``X-Correlation-Id`` is bounded at this length.
_CORRELATION_ID_MAX_LEN = 128

#: The resource family this router serves.
_RESOURCE = "productSpecification"

#: The reference-data resource family (add-reference-data-management).
_REFERENCE_DATA = "referenceData"

#: The promotion-request resource family (add-catalog-effective-dates-and-
#: promotion).
_PROMOTION_REQUEST = "promotionRequest"

#: The read-only audit-record collection (add-catalog-effective-dates-and-
#: promotion task 5.2). Write methods are refused with a TMF-shaped 405.
_AUDIT_RECORD = "auditRecord"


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
    if _REFERENCE_DATA in segments:
        # No DELETE route exists — retire-never-delete is structural (T-4):
        # any other method on /referenceData[/{id}] matches nothing → 404.
        rest = segments[segments.index(_REFERENCE_DATA) + 1 :]
        if not rest:
            if method == "GET":
                return reference_data.list_handler
            if method == "POST":
                return reference_data.create_handler
            return None
        if len(rest) == 1 and method in ("GET", "PATCH"):
            return reference_data.item_handler
        return None
    if _PROMOTION_REQUEST in segments:
        # Promotion requests (add-catalog-effective-dates-and-promotion):
        # list/create on the collection, get on the item, and the four
        # POST sub-resource actions. Any other method/shape matches nothing.
        rest = segments[segments.index(_PROMOTION_REQUEST) + 1 :]
        if not rest:
            if method == "GET":
                return promotions.list_handler
            if method == "POST":
                return promotions.create_handler
            return None
        if len(rest) == 1:
            if method == "GET":
                return promotions.item_handler
            return None
        if len(rest) == 2 and method == "POST":
            action = rest[1]
            if action == "approve":
                return promotions.approve_handler
            if action == "reject":
                return promotions.reject_handler
            if action == "cancel":
                return promotions.cancel_handler
            if action == "rollback":
                return promotions.rollback_handler
        return None
    if _AUDIT_RECORD in segments:
        # The read-only audit-record collection (task 5.2): GET → the read
        # handlers; a write method (POST/PUT/PATCH/DELETE) is refused with a
        # TMF-shaped 405 (the write operations are absent from the contract —
        # no DML path exists; a refused operation writes nothing).
        rest = segments[segments.index(_AUDIT_RECORD) + 1 :]
        if not rest:
            if method == "GET":
                return audit.list_handler
            if method in ("POST", "PUT", "PATCH", "DELETE"):
                return _audit_record_write_refusal
            return None
        if len(rest) == 1:
            if method == "GET":
                return audit.get_handler
            if method in ("POST", "PUT", "PATCH", "DELETE"):
                return _audit_record_write_refusal
            return None
        return None
    if _RESOURCE not in segments:
        return None
    rest = segments[segments.index(_RESOURCE) + 1 :]
    if not rest:
        if method == "GET":
            return specifications.list_handler
        if method == "POST":
            return specifications.create_handler
        return None
    if len(rest) == 1:
        if method in ("GET", "PATCH", "DELETE"):
            return specifications.item_handler
        return None
    if len(rest) == 2 and rest[1] == "serviceLink" and method == "POST":
        return specifications.service_link_handler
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


def _audit_record_write_refusal(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """The router-side TMF-shaped ``405`` for a write method on the read-only
    ``auditRecord`` collection (task 5.2, design › Handlers / Error model).

    The write operations are deliberately absent from the contract (no write
    operation exists; the audit table is append-only with no DML path), so this
    is an explicit refusal, not a routed operation: it runs no handler, no auth,
    no idempotency and **writes nothing** (the entry set is unchanged). The
    correlation id is echoed."""
    headers = _lowered_headers(event)
    correlation_id = resolve_correlation_id(headers) or new_correlation_id()
    body = {
        "code": "405",
        "reason": "MethodNotAllowed",
        "message": (
            "The auditRecord collection is read-only; audit entries are "
            "append-only and written exclusively by the state-change "
            "transactions."
        ),
        "status": "405",
    }
    return _proxy_response(405, body, correlation_id)


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Lambda entry point: dispatch the request to its per-route handler.

    Each per-route handler is a full ``tmf_handler`` (authentication is
    required-by-default), so this router only selects the handler by method +
    path; the handler authenticates, authorizes, parses and executes.

    TM-03: an ``X-Correlation-Id`` longer than 128 characters is rejected with
    a TMF 400 before dispatch. A route that matches nothing returns a TMF-shaped
    404.
    """
    headers = _lowered_headers(event)

    # TM-03: bound the inbound correlation id before it flows anywhere.
    raw_correlation = headers.get("x-correlation-id")
    if raw_correlation is not None and len(raw_correlation) > _CORRELATION_ID_MAX_LEN:
        status, body = tmf_error_response(
            TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="X-Correlation-Id exceeds the 128-character bound",
            )
        )
        return _proxy_response(status, body, new_correlation_id())

    method = _extract_method(event)
    path = _extract_path(event)
    route_handler = _match_handler(path, method)
    if route_handler is None:
        status, body = tmf_error_response(TmfApiError(TmfErrorKind.NOT_FOUND))
        correlation_id = resolve_correlation_id(headers) or new_correlation_id()
        return _proxy_response(status, body, correlation_id)

    return route_handler(event, context)
