"""The service-catalog Lambda entry point — a single path-dispatching router.

The stack wires every contract route of ``galaxy-dev-service-catalog`` (base path
``/tmf-api/serviceCatalogManagement/v5``) to **one** Lambda whose handler is
``service_catalog.router.handler``. Dispatch matches the first path segment that
names a resource family, then the method and the remaining segments:

| Route                                                    | Handler module            |
|----------------------------------------------------------|---------------------------|
| ``GET/POST /serviceSpecification``                       | ``spec_handlers``         |
| ``GET/PATCH/DELETE /serviceSpecification/{id}``          | ``spec_handlers``         |
| ``PUT/DELETE /serviceSpecification/{id}/fulfillmentPatternRef`` | ``spec_handlers``  |
| ``GET/POST /fulfillmentPattern``                         | ``pattern_handlers``      |
| ``GET/PATCH/DELETE /fulfillmentPattern/{id}``            | ``pattern_handlers``      |
| ``POST /fulfillmentPattern/{id}/dryRun``                 | ``pattern_handlers``      |
| ``GET/POST /decompositionRule``                          | ``rule_handlers``         |
| ``GET/PATCH/DELETE /decompositionRule/{id}``             | ``rule_handlers``         |
| ``POST /decompositionEvaluation``                        | ``rule_handlers``         |
| ``GET/POST /referenceData``                              | ``reference_data``        |
| ``GET/PATCH /referenceData/{id}``                        | ``reference_data``        |
| ``GET/POST /archetype`` · ``GET/PATCH /archetype/{id}``  | ``archetypes``            |
| ``GET/POST /modifier`` · ``GET/PATCH /modifier/{id}``    | ``modifiers``             |
| ``GET /archetypeResolution``                             | ``resolution``            |
| ``GET/POST /promotionRequest``                           | ``promotions``            |
| ``GET /promotionRequest/{id}``                           | ``promotions``            |
| ``POST /promotionRequest/{id}/{approve,reject,cancel,rollback}`` | ``promotions``    |
| ``GET /auditRecord`` · ``GET /auditRecord/{id}``         | ``audit``                 |
| ``POST/PUT/PATCH/DELETE /auditRecord[/{id}]``            | TMF-shaped 405 refusal    |
| anything else                                            | TMF-shaped 404            |

``referenceData`` has **no DELETE route** (retire-never-delete is structural —
add-reference-data-management, ADR-0021 decision 2): a ``DELETE``/``PUT`` or
any other method on ``/referenceData[/{id}]`` matches nothing and answers the
delivered TMF 404 (threat-model T-4 / V-1). The same holds for the archetype and
modifier registry definitions (add-archetype-registry, ADR-0034 decision 6): no
``DELETE``/``PUT`` or other method on ``/archetype[/{id}]`` or
``/modifier[/{id}]`` is routed, and ``/archetypeResolution`` is ``GET`` only;
every other method or shape matches nothing and answers the TMF 404
(threat-model T-3 / V-2).

Authentication is required-by-default in every per-route ``tmf_handler`` (a known
route always authenticates before any work); only an unmatched route is answered
here (404 — it addresses no protected data). **TM-SC-2:** the raw request body is
bounded here (64 KB; 256 KB for fulfillment-pattern create/patch) before dispatch.
A non-UUID id is a 404 (decided in the handlers). The correlation id is validated
by the handler factory (invalid values are replaced, never echoed).
"""

from __future__ import annotations

import base64
import importlib
import json
from collections.abc import Callable
from typing import Any

from galaxy_common.observability import new_correlation_id, resolve_correlation_id
from galaxy_common.tmf import TmfApiError, TmfErrorKind, tmf_error_response

from service_catalog.config import MAX_BODY_BYTES, MAX_PATTERN_BODY_BYTES

__all__ = ["handler"]

type _Handler = Callable[[dict[str, Any], Any], dict[str, Any]]

_SPEC = "service_catalog.spec_handlers"
_PATTERN = "service_catalog.pattern_handlers"
_RULE = "service_catalog.rule_handlers"
_REFERENCE_DATA = "service_catalog.reference_data"
_AUDIT = "service_catalog.audit"
_PROMOTIONS = "service_catalog.promotions"
_ARCHETYPES = "service_catalog.archetypes"
_MODIFIERS = "service_catalog.modifiers"
_RESOLUTION = "service_catalog.resolution"

#: ``resource → [(rest-segment count, trailing segment, methods, module, attribute)]``
_ROUTES: dict[str, list[tuple[int, str | None, frozenset[str], str, str]]] = {
    "serviceSpecification": [
        (0, None, frozenset({"GET"}), _SPEC, "list_handler"),
        (0, None, frozenset({"POST"}), _SPEC, "create_handler"),
        (1, None, frozenset({"GET", "PATCH", "DELETE"}), _SPEC, "item_handler"),
        (
            2,
            "fulfillmentPatternRef",
            frozenset({"PUT", "DELETE"}),
            _SPEC,
            "pattern_ref_handler",
        ),
    ],
    "fulfillmentPattern": [
        (0, None, frozenset({"GET"}), _PATTERN, "list_handler"),
        (0, None, frozenset({"POST"}), _PATTERN, "create_handler"),
        (1, None, frozenset({"GET", "PATCH", "DELETE"}), _PATTERN, "item_handler"),
        (2, "dryRun", frozenset({"POST"}), _PATTERN, "dry_run_handler"),
    ],
    "decompositionRule": [
        (0, None, frozenset({"GET"}), _RULE, "list_handler"),
        (0, None, frozenset({"POST"}), _RULE, "create_handler"),
        (1, None, frozenset({"GET", "PATCH", "DELETE"}), _RULE, "item_handler"),
    ],
    "decompositionEvaluation": [
        (0, None, frozenset({"POST"}), _RULE, "evaluation_handler"),
    ],
    # Promotion requests (add-catalog-effective-dates-and-promotion):
    # list/create on the collection, get on the item, and the four POST
    # sub-resource actions. Any other method/shape matches nothing.
    "promotionRequest": [
        (0, None, frozenset({"GET"}), _PROMOTIONS, "list_handler"),
        (0, None, frozenset({"POST"}), _PROMOTIONS, "create_handler"),
        (1, None, frozenset({"GET"}), _PROMOTIONS, "item_handler"),
        (2, "approve", frozenset({"POST"}), _PROMOTIONS, "approve_handler"),
        (2, "reject", frozenset({"POST"}), _PROMOTIONS, "reject_handler"),
        (2, "cancel", frozenset({"POST"}), _PROMOTIONS, "cancel_handler"),
        (2, "rollback", frozenset({"POST"}), _PROMOTIONS, "rollback_handler"),
    ],
    # Archetype and modifier registry definitions (add-archetype-registry,
    # ADR-0034 decision 6): create, read, merge-patch and collection retrieval
    # only. No DELETE route exists — retire-never-delete is structural (T-3):
    # any DELETE/PUT or other method on /archetype[/{id}] or /modifier[/{id}]
    # matches nothing → TMF 404 (V-2).
    "archetype": [
        (0, None, frozenset({"GET"}), _ARCHETYPES, "list_handler"),
        (0, None, frozenset({"POST"}), _ARCHETYPES, "create_handler"),
        (1, None, frozenset({"GET", "PATCH"}), _ARCHETYPES, "item_handler"),
    ],
    "modifier": [
        (0, None, frozenset({"GET"}), _MODIFIERS, "list_handler"),
        (0, None, frozenset({"POST"}), _MODIFIERS, "create_handler"),
        (1, None, frozenset({"GET", "PATCH"}), _MODIFIERS, "item_handler"),
    ],
    # Read-only resolution query (Workflow C): GET only; other methods 404.
    "archetypeResolution": [
        (0, None, frozenset({"GET"}), _RESOLUTION, "resolve_handler"),
    ],
    # No DELETE route exists — retire-never-delete is structural (T-4): any
    # other method on /referenceData[/{id}] matches nothing → 404.
    "referenceData": [
        (0, None, frozenset({"GET"}), _REFERENCE_DATA, "list_handler"),
        (0, None, frozenset({"POST"}), _REFERENCE_DATA, "create_handler"),
        (1, None, frozenset({"GET", "PATCH"}), _REFERENCE_DATA, "item_handler"),
    ],
    # The read-only audit-record collection (add-catalog-effective-dates-and-
    # promotion task 5.2). GET → the read handlers; a write method
    # (POST/PUT/PATCH/DELETE) is refused with a TMF-shaped 405 (the write
    # operations are absent from the contract — no DML path exists; a refused
    # operation runs no handler and writes nothing).
    "auditRecord": [
        (0, None, frozenset({"GET"}), _AUDIT, "list_handler"),
        (
            0,
            None,
            frozenset({"POST", "PUT", "PATCH", "DELETE"}),
            "service_catalog.router",
            "_audit_record_write_refusal",
        ),
        (1, None, frozenset({"GET"}), _AUDIT, "get_handler"),
        (
            1,
            None,
            frozenset({"POST", "PUT", "PATCH", "DELETE"}),
            "service_catalog.router",
            "_audit_record_write_refusal",
        ),
    ],
}


def _http(event: Any) -> dict[str, Any]:
    context = event.get("requestContext") if isinstance(event, dict) else None
    http = context.get("http") if isinstance(context, dict) else None
    return http if isinstance(http, dict) else {}


def _lowered_headers(event: Any) -> dict[str, str]:
    raw = event.get("headers") if isinstance(event, dict) else None
    if not isinstance(raw, dict):
        return {}
    return {str(k).lower(): str(v) for k, v in raw.items()}


def _match(path: str, method: str) -> tuple[str, int, str, str] | None:
    """``(resource, rest-segment count, module, attribute)`` or ``None``."""
    segments = [s for s in path.split("/") if s]
    for index, segment in enumerate(segments):
        if segment not in _ROUTES:
            continue
        rest = segments[index + 1 :]
        for count, trailing, methods, module, attribute in _ROUTES[segment]:
            if len(rest) != count or method not in methods:
                continue
            if trailing is not None and rest[1] != trailing:
                continue
            return segment, count, module, attribute
        return None
    return None


def _body_size(event: dict[str, Any]) -> int:
    body = event.get("body")
    if not isinstance(body, str):
        return 0
    if event.get("isBase64Encoded"):
        try:
            return len(base64.b64decode(body, validate=False))
        except ValueError:
            return len(body)
    return len(body.encode("utf-8"))


def _body_limit(resource: str, depth: int, method: str) -> int:
    # Only pattern create (collection POST) and pattern PATCH carry a DSL document.
    if resource == "fulfillmentPattern" and depth <= 1 and method in ("POST", "PATCH"):
        return MAX_PATTERN_BODY_BYTES
    return MAX_BODY_BYTES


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


def _error(exc: TmfApiError, headers: dict[str, str]) -> dict[str, Any]:
    status, body = tmf_error_response(exc)
    return _proxy_response(
        status, body, resolve_correlation_id(headers) or new_correlation_id()
    )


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
    """Lambda entry point: bound the body, select the per-route handler, delegate."""
    headers = _lowered_headers(event)
    http = _http(event)
    method = str(http.get("method", "")).upper()
    path = http.get("path") if isinstance(http.get("path"), str) else ""

    matched = _match(str(path), method)
    if matched is None:
        return _error(TmfApiError(TmfErrorKind.NOT_FOUND), headers)
    resource, depth, module, attribute = matched

    if _body_size(event) > _body_limit(resource, depth, method):
        return _error(
            TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="The request body exceeds the size limit for this route",
            ),
            headers,
        )
    route_handler: _Handler = getattr(importlib.import_module(module), attribute)
    return route_handler(event, context)
