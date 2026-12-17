"""The product-ordering Lambda entry point — a single path-dispatching router
(design §5 — task 4.2).

The product-ordering stack (``infra/lib/product-ordering-stack.ts``) wires the
contract routes of ``galaxy-dev-product-ordering`` (base path
``/tmf-api/productOrderingManagement/v5``) to **one** Lambda whose entry point
is ``product_ordering.router.handler``. This module dispatches by request
method + path segments to the per-route ``tmf_handler`` handlers; each
per-route handler then does its own full ``tmf_handler`` processing
(correlation, parsing, authentication, authorization, idempotency).

Dispatch matches the **first path segment** (``productOrder`` /
``cancelProductOrder`` — robust to the API base path), then the method and the
remaining segments:

| Route                                          | Handler        |
|------------------------------------------------|----------------|
| ``GET /productOrder``                          | ``list``       |
| ``POST /productOrder``                         | ``create``     |
| ``GET``/``PATCH /productOrder/{id}``           | ``item``       |
| ``POST /productOrder/{id}/fulfillmentStatusReport`` | ``report`` |
| ``POST /productOrder/{id}/hold``               | ``hold``       |
| ``POST /productOrder/{id}/unhold``             | ``unhold``     |
| ``POST``/``GET /productOrder/{id}/productOrderItemRelationship`` | ``relationships`` |
| ``POST /cancelProductOrder``                   | ``cancel``     |
| ``GET /cancelProductOrder/{id}``               | ``cancel_item`` |
| ``GET``/``POST /intakeRoutingRule``               | ``intake_rules`` routing list/create |
| ``GET``/``PATCH /intakeRoutingRule/{id}``         | ``intake_rules`` routing item |
| ``GET``/``POST /contractedValueValidationRule``   | ``intake_rules`` validation list/create |
| ``GET``/``PATCH /contractedValueValidationRule/{id}`` | ``intake_rules`` validation item |
| anything else                                  | TMF-shaped 404 |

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

from product_ordering import (
    accept,
    cancellation,
    intake_rules,
    orders,
    relationships,
    reports,
)

__all__ = ["handler"]

#: ``(event, context) -> proxy-response`` — the shape of every tmf_handler.
_Handler = Callable[[dict[str, Any], Any], dict[str, Any]]

#: The resource families this router serves.
_FAMILIES = (
    "productOrder",
    "cancelProductOrder",
    "intakeRoutingRule",
    "contractedValueValidationRule",
    "auditRecord",
)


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
    # path, like the product-catalog router).
    family_index = next(
        (index for index, segment in enumerate(segments) if segment in _FAMILIES),
        None,
    )
    if family_index is None:
        return None
    family = segments[family_index]
    rest = segments[family_index + 1 :]

    if family == "cancelProductOrder":
        if not rest and method == "POST":
            return cancellation.cancel_handler
        if len(rest) == 1 and method == "GET":
            return cancellation.cancel_item_handler
        return None

    if family == "intakeRoutingRule":
        if not rest:
            if method == "GET":
                return intake_rules.routing_list_handler
            if method == "POST":
                return intake_rules.routing_create_handler
            return None
        if len(rest) == 1 and method in ("GET", "PATCH"):
            return intake_rules.routing_item_handler
        return None

    if family == "contractedValueValidationRule":
        if not rest:
            if method == "GET":
                return intake_rules.contracted_value_list_handler
            if method == "POST":
                return intake_rules.contracted_value_create_handler
            return None
        if len(rest) == 1 and method in ("GET", "PATCH"):
            return intake_rules.contracted_value_item_handler
        return None

    if family == "auditRecord":
        # The read-only audit-history collection (add-entity-audit-trail):
        # GET → the list handler; a write method is refused with a TMF-shaped
        # 405 (the operation is absent from the contracts — "no write
        # operation exists anywhere"; a refused operation writes nothing).
        if not rest:
            if method == "GET":
                return orders.list_audit_record_handler
            if method in ("POST", "PUT", "PATCH", "DELETE"):
                return _audit_record_write_refusal
        return None

    # family == "productOrder"
    if not rest:
        if method == "GET":
            return orders.list_handler
        if method == "POST":
            return accept.create_handler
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
        if method in ("POST", "GET") and action == "productOrderItemRelationship":
            return relationships.relationship_handler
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


def _audit_record_write_refusal(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """The router-side TMF-shaped ``405`` for a write method on the read-only
    ``auditRecord`` collection (add-entity-audit-trail, design › Handlers /
    Error model).

    The API is an ANY-method proxy route, so ``POST``/``PUT``/``PATCH``/
    ``DELETE`` reach the handler and are refused here — **not** by the gateway
    default (a plain-body 405 could not satisfy the spec's "refused with a TMF
    ``Error`` body"). The operation is deliberately absent from the contracts
    (no write operation exists), so this is an explicit refusal, not a routed
    operation: it runs no handler, no auth, no idempotency and **writes
    nothing** (the entry set is unchanged — threat-model T-1 / V-1). The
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
