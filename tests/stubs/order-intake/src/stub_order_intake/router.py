"""The stub receiver Lambda entry point — dispatch + M2M auth (design §7).

The stack routes ``ANY /tmf-api/productOrderingManagement/v5/<proxy+>`` to this
Lambda. Two operations:

| Route                              | Handler                  |
|------------------------------------|--------------------------|
| ``POST .../productOrder``          | ``accept_product_order`` |
| ``POST .../cancelProductOrder``    | ``accept_cancellation``  |

Authentication is required-by-default (``tmf_handler`` with the stub's
``AuthConfig``): an M2M Bearer token, RS256/JWKS-verified, audience = the CPQ
simulator's dedicated client id. Unauthenticated → TMF-shaped 401 (T-10). The
stub's dedupe is its own (``IDEM#``/``EXTERNAL#`` records in ``stub-orders``),
run inside the handler — not the platform ``IdempotencyGateway``.
"""

from __future__ import annotations

import json
from typing import Any

from galaxy_common.handler import TmfRequest, TmfResponse, tmf_handler
from galaxy_common.observability import new_correlation_id, resolve_correlation_id
from galaxy_common.tmf import TmfApiError, TmfErrorKind, tmf_error_response

from stub_order_intake import deps
from stub_order_intake.handler import accept_cancellation, accept_product_order

__all__ = ["handler"]

#: Base path of the deployed stub HTTP API (design §6c).
API_BASE_PATH = "/tmf-api/productOrderingManagement/v5"

_PRODUCT_ORDER = "/productOrder"
_CANCEL_PRODUCT_ORDER = "/cancelProductOrder"


def _accept_product_order(request: TmfRequest) -> TmfResponse:
    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="a JSON object body is required",
        )
    idempotency_key = request.headers.get("idempotency-key")
    correlation_id = request.headers.get("x-correlation-id", "")
    result = accept_product_order(
        request.json, idempotency_key=idempotency_key, correlation_id=correlation_id
    )
    return TmfResponse(status=result.status, body=result.body, headers=result.headers)


def _accept_cancellation(request: TmfRequest) -> TmfResponse:
    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="a JSON object body is required",
        )
    correlation_id = request.headers.get("x-correlation-id", "")
    result = accept_cancellation(request.json, correlation_id=correlation_id)
    return TmfResponse(status=result.status, body=result.body, headers=result.headers)


# Required-by-default auth: the stub's M2M audience (the simulator's client id).
product_order_handler = tmf_handler(
    _accept_product_order,
    auth=deps.stub_auth_config(),
    handler_name="stub-accept-product-order",
)
cancel_product_order_handler = tmf_handler(
    _accept_cancellation,
    auth=deps.stub_auth_config(),
    handler_name="stub-accept-cancellation",
)


def _http(event: Any) -> dict[str, Any]:
    context = event.get("requestContext") if isinstance(event, dict) else None
    http = context.get("http") if isinstance(context, dict) else None
    return http if isinstance(http, dict) else {}


def _proxy_response(
    status: int, body: dict[str, Any], correlation_id: str
) -> dict[str, Any]:
    return {
        "statusCode": status,
        "body": json.dumps(body),
        "headers": {
            "content-type": "application/json",
            "x-correlation-id": correlation_id,
        },
    }


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Lambda entry point: select the per-route handler, delegate."""
    raw_headers = event.get("headers") if isinstance(event, dict) else None
    headers = (
        {str(k).lower(): str(v) for k, v in raw_headers.items()}
        if isinstance(raw_headers, dict)
        else {}
    )
    http = _http(event)
    method = str(http.get("method", "")).upper()
    raw_path = http.get("path")
    path = raw_path if isinstance(raw_path, str) else ""

    if not path.startswith(API_BASE_PATH):
        return _error_response(TmfApiError(TmfErrorKind.NOT_FOUND), headers)
    rest = path[len(API_BASE_PATH) :].strip("/")

    if method == "POST" and rest == _PRODUCT_ORDER.lstrip("/"):
        return product_order_handler(event, context)
    if method == "POST" and rest == _CANCEL_PRODUCT_ORDER.lstrip("/"):
        return cancel_product_order_handler(event, context)
    return _error_response(TmfApiError(TmfErrorKind.NOT_FOUND), headers)


def _error_response(exc: TmfApiError, headers: dict[str, str]) -> dict[str, Any]:
    status, body = tmf_error_response(exc)
    correlation = resolve_correlation_id(headers) or new_correlation_id()
    return _proxy_response(status, body, correlation)
