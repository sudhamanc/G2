"""The ``orchestration.router`` Lambda — API Gateway HTTP API proxy entry.

First-segment routing over the **17 operations** under
``/tmf-api/processFlowManagement/v4`` (TMF701 v4 — 10 reads on the TMF701
surface + the ``falloutTask``/``orderStatus``/``manualTask`` resources, and
7 Galaxy-extension commands); handler-side Cognito JWT verification (RS256/
JWKS) on **every** route, the **Cedar gate on all 17** through the delivered
``galaxy_common.policy.authorize`` helper — commands
(``triggerPlanBuilding``, ``submitAmendment``, ``submitCancellation``,
``hold/unhold``, ``actOnFalloutTask``) → ``orchestrationCommand``; **every
read** on the TMF701 surface and the ``falloutTask`` resource →
``viewOrchestrationData`` (m-1129/TM-ORCH-01 — **not** customerProjectManager);
both fail closed (VP unavailable → 503 ``ServiceUnavailable``, never access);
missing/invalid token → 401, unauthorized → 403, both TMF-shaped with **no
state change**; the full error-model mapping (design › Error model) and
``resolve_correlation_id`` substitution at the boundary are the delivered
``tmf_handler`` invariants.

Dispatch matches the **first path segment** (``processFlow`` / ``job`` /
``planBuildingTrigger`` / ``falloutTask`` / ``orderStatus`` — robust to the
API base path, the delivered service-ordering pattern), then the method and
the remaining segments:

| Route                                          | Handler            |
|------------------------------------------------|--------------------|
| ``GET /processFlow``                           | ``list``           |
| ``GET /processFlow/{id}``                      | ``retrieve``       |
| ``GET /processFlow/{id}/job``                  | ``job list``       |
| ``POST /processFlow/{id}/amendment``           | ``amendment``      |
| ``POST /processFlow/{id}/cancellation``        | ``cancellation``   |
| ``POST /processFlow/{id}/hold``                | ``hold``           |
| ``POST /processFlow/{id}/unhold``              | ``unhold``         |
| ``GET /job``                                   | ``list``           |
| ``GET /job/{id}``                              | ``retrieve``       |
| ``POST /planBuildingTrigger``                  | ``trigger``        |
| ``GET /falloutTask``                           | ``list``           |
| ``GET /falloutTask/{id}``                      | ``retrieve``       |
| ``POST /falloutTask/{id}/actions``             | ``action``         |
| ``GET /orderStatus/{orderId}``                 | ``order status``   |
| ``GET /manualTask``                            | ``list``           |
| ``GET /manualTask/{id}``                       | ``retrieve``       |
| ``POST /manualTask/{id}/completion``           | ``completion``     |
| anything else                                  | TMF-shaped 404     |

Authentication is **not** done here: it is required-by-default in every
per-route ``tmf_handler`` (TM-02), so a known route always authenticates (and
the Cedar gate runs) before any work; only a route that matches nothing is
answered directly (404 — it addresses no protected data).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from galaxy_common.observability import new_correlation_id, resolve_correlation_id
from galaxy_common.tmf import TmfApiError, TmfErrorKind, tmf_error_response
from orchestration import commands, manual_tasks, reads

__all__ = ["handler"]

#: ``(event, context) -> proxy-response`` — the shape of every tmf_handler.
_Handler = Callable[[dict[str, Any], Any], dict[str, Any]]

#: The resource families this router serves.
_FAMILIES = (
    "processFlow",
    "job",
    "planBuildingTrigger",
    "falloutTask",
    "orderStatus",
    "auditRecord",
    "manualTask",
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
    """The per-route handler for ``(path, method)``, or None when no route.

    The ``{id}`` segments match any non-empty segment — the per-route handler
    UUID-validates the id (a malformed id is a TMF-shaped 404, never a 500).
    """
    segments = [segment for segment in path.split("/") if segment]
    # The family segment appears after the API base path (robust to the base
    # path, like the service-ordering router).
    family_index = next(
        (index for index, segment in enumerate(segments) if segment in _FAMILIES),
        None,
    )
    if family_index is None:
        return None
    family = segments[family_index]
    rest = segments[family_index + 1 :]

    if family == "processFlow":
        if not rest:
            if method == "GET":
                return reads.list_process_flow_handler
            return None
        if len(rest) == 1:
            if method == "GET" and rest[0]:
                return reads.retrieve_process_flow_handler
            return None
        if len(rest) == 2 and rest[0] and rest[1] == "job":
            if method == "GET":
                return reads.list_process_flow_job_handler
            return None
        if len(rest) == 2 and rest[0]:
            action = rest[1]
            if method != "POST":
                return None
            if action == "amendment":
                return commands.submit_amendment_handler
            if action == "cancellation":
                return commands.submit_cancellation_handler
            if action == "hold":
                return commands.hold_process_flow_handler
            if action == "unhold":
                return commands.unhold_process_flow_handler
            return None
        return None

    if family == "job":
        if not rest:
            if method == "GET":
                return reads.list_job_handler
            return None
        if len(rest) == 1 and rest[0] and method == "GET":
            return reads.retrieve_job_handler
        return None

    if family == "planBuildingTrigger":
        if not rest and method == "POST":
            return commands.trigger_plan_building_handler
        return None

    if family == "falloutTask":
        if not rest:
            if method == "GET":
                return reads.list_fallout_task_handler
            return None
        if len(rest) == 1 and rest[0] and method == "GET":
            return reads.retrieve_fallout_task_handler
        if len(rest) == 2 and rest[0] and rest[1] == "actions":
            if method == "POST":
                return commands.act_on_fallout_task_handler
            return None
        return None

    if family == "auditRecord":
        # The read-only audit-history collection (add-entity-audit-trail):
        # GET → the list handler; a write method is refused with a TMF-shaped
        # 405 (the operation is absent from the contracts — "no write
        # operation exists anywhere"; a refused operation writes nothing).
        if not rest:
            if method == "GET":
                return reads.list_audit_record_handler
            if method in ("POST", "PUT", "PATCH", "DELETE"):
                return _audit_record_write_refusal
        return None

    if family == "manualTask":
        # add-capability-registry (design §8): the manual-task reads and the
        # synchronous completion command. No create/delete/patch route exists.
        if not rest:
            if method == "GET":
                return manual_tasks.list_manual_task_handler
            return None
        if len(rest) == 1 and rest[0]:
            if method == "GET":
                return manual_tasks.retrieve_manual_task_handler
            return None
        if len(rest) == 2 and rest[0] and rest[1] == "completion":
            if method == "POST":
                return manual_tasks.complete_manual_task_handler
            return None
        return None

    # family == "orderStatus"
    if len(rest) == 1 and rest[0] and method == "GET":
        return reads.retrieve_order_status_handler
    return None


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
    required-by-default; the Cedar gate runs inside), so this router only
    selects the handler by method + path; the handler authenticates,
    authorizes, parses and executes. A route that matches nothing returns a
    TMF-shaped 404.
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
