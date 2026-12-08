"""The model-registry Lambda entry point — a single path-dispatching router
(design §9 — task 4.1).

The model-registry stack (``infra/lib/model-registry-stack.ts``) wires the
sixteen contract routes of ``galaxy-dev-model-registry`` under the single
base path ``/tmf-api/modelRegistryManagement/v1`` to **one** Lambda whose
entry point is ``model_registry.router.handler``. This module dispatches by
base path then resource + segments, to the per-route ``tmf_handler``
handlers; each per-route handler then does its own full ``tmf_handler``
processing (correlation, parsing, authentication, authorization, the
required ``Idempotency-Key``).

| Route                                                     | Handler                |
|-----------------------------------------------------------|------------------------|
| ``GET /modelProfile``                                     | ``listModelProfile``   |
| ``POST /modelProfile``                                    | ``createModelProfile`` |
| ``GET /modelProfile/{id}``                                | ``getModelProfile``    |
| ``PATCH /modelProfile/{id}``                              | ``patchModelProfile``  |
| ``DELETE /modelProfile/{id}``                             | ``deleteModelProfile`` |
| ``POST /modelProfile/{id}/activate``                      | ``activateModelProfile`` |
| ``POST /modelProfile/{id}/deactivate``                    | ``deactivateModelProfile`` |
| ``POST /modelProfile/{id}/test``                          | ``testModelProfile``   |
| ``GET /modelProfileResolution/{name}``                    | ``resolveModelProfile`` |
| ``GET /agentModelBinding``                                | ``listAgentModelBinding`` |
| ``POST /agentModelBinding``                               | ``createAgentModelBinding`` |
| ``GET /agentModelBinding/{id}``                           | ``getAgentModelBinding`` |
| ``PATCH /agentModelBinding/{id}``                         | ``patchAgentModelBinding`` |
| ``DELETE /agentModelBinding/{id}``                        | ``deleteAgentModelBinding`` |
| ``GET /registryAuditEntry``                               | ``listRegistryAuditEntry`` |
| ``GET /registryAuditEntry/{id}``                          | ``getRegistryAuditEntry`` |
| anything else                                             | TMF-shaped 404         |

**Correlation boundary (m-0139 lesson):** ``X-Correlation-Id`` is **not**
bounded or rejected here — the delivered ``resolve_correlation_id``
**substitutes** a fresh id for a malformed value (never echoes the raw one),
so the contract deliberately declares no ``maxLength`` on the header.

Authentication is **not** done here: it is required-by-default in every
per-route ``tmf_handler`` (TM-02), so a known route always authenticates
before any work; only a route that matches nothing is answered directly
(404 — it addresses no protected data).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

from galaxy_common.observability import new_correlation_id, resolve_correlation_id
from galaxy_common.tmf import TmfApiError, TmfErrorKind, tmf_error_response

from model_registry import audit, bindings, profiles, resolution

__all__ = ["handler"]

#: ``(event, context) -> proxy-response`` — the shape of every tmf_handler.
_Handler = Callable[[dict[str, Any], Any], dict[str, Any]]

#: The API base path this router serves (contract › servers).
BASE_PATH_SEGMENTS = ("tmf-api", "modelRegistryManagement")

#: The API version segment (``v1``) — skipped when matching the resources.
_VERSION_RE = re.compile(r"^v\d+$")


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

    # The base path: /tmf-api/modelRegistryManagement/{version}/{resource}/{id}.
    if len(segments) < 3 or segments[:2] != list(BASE_PATH_SEGMENTS):
        return None
    rest = segments[2:]
    if rest and _VERSION_RE.match(rest[0]):
        rest = rest[1:]  # skip the API version segment (v1)
    if not rest:
        return None

    resource, *tail = rest

    if resource == "modelProfile":
        if not tail and method == "GET":
            return profiles.list_model_profile_handler
        if not tail and method == "POST":
            return profiles.create_model_profile_handler
        if len(tail) == 1:
            if method == "GET":
                return profiles.get_model_profile_handler
            if method == "PATCH":
                return profiles.patch_model_profile_handler
            if method == "DELETE":
                return profiles.delete_model_profile_handler
        if len(tail) == 2 and method == "POST":
            if tail[1] == "activate":
                return profiles.activate_model_profile_handler
            if tail[1] == "deactivate":
                return profiles.deactivate_model_profile_handler
            if tail[1] == "test":
                return profiles.test_model_profile_handler
        return None

    if resource == "modelProfileResolution":
        if len(tail) == 1 and method == "GET":
            return resolution.resolve_model_profile_handler
        return None

    if resource == "agentModelBinding":
        if not tail and method == "GET":
            return bindings.list_agent_model_binding_handler
        if not tail and method == "POST":
            return bindings.create_agent_model_binding_handler
        if len(tail) == 1:
            if method == "GET":
                return bindings.get_agent_model_binding_handler
            if method == "PATCH":
                return bindings.patch_agent_model_binding_handler
            if method == "DELETE":
                return bindings.delete_agent_model_binding_handler
        return None

    if resource == "registryAuditEntry":
        if not tail and method == "GET":
            return audit.list_registry_audit_entry_handler
        if len(tail) == 1 and method == "GET":
            return audit.get_registry_audit_entry_handler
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

    route = _match_handler(path, method)
    if route is None:
        # The 404 still carries the request's correlation id (the factory
        # pattern): resolve it defensively (substitution, never echo).
        correlation_id = (
            resolve_correlation_id(_lowered_headers(event)) or new_correlation_id()
        )
        status, body = tmf_error_response(TmfApiError(TmfErrorKind.NOT_FOUND))
        return {
            "statusCode": status,
            "body": json.dumps(body),
            "headers": {
                "content-type": "application/json",
                "x-correlation-id": correlation_id,
            },
        }
    return route(event, context)
