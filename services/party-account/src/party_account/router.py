"""The party-account Lambda entry point — a single path-dispatching router
(design §7 — task 4.1).

The party-account stack (``infra/lib/party-account-stack.ts``) wires the
thirteen contract routes of ``galaxy-dev-party-account`` (the three TMF base
paths + the marked Galaxy-extension base path) to **one** Lambda whose entry
point is ``party_account.router.handler``. This module dispatches by base path
(``customerManagement`` / ``partyManagement`` / ``accountManagement`` / the
Galaxy extension) then method + remaining segments, to the per-route
``tmf_handler`` handlers; each per-route handler then does its own full
``tmf_handler`` processing (correlation, parsing, authentication,
authorization, idempotency).

| Route                                                    | Handler          |
|----------------------------------------------------------|------------------|
| ``GET /tmf-api/customerManagement/v5/customer``          | ``listCustomer`` |
| ``GET /tmf-api/customerManagement/v5/customer/{id}``     | ``getCustomer``  |
| ``GET /tmf-api/partyManagement/v5/partyRole``            | ``listPartyRole``|
| ``GET /tmf-api/partyManagement/v5/partyRole/{id}``       | ``getPartyRole`` |
| ``GET /tmf-api/accountManagement/v5/account``            | ``listAccount``  |
| ``GET /tmf-api/accountManagement/v5/account/{id}``       | ``getAccount``   |
| ``GET /galaxy/party-account/v1/reference/{type}/{extId}``| ``resolveReferenceByExternalId`` |
| ``POST /galaxy/party-account/v1/resolvePartyContext``    | ``resolvePartyContext`` |
| ``GET /galaxy/party-account/v1/partyInteraction``        | ``listPartyInteraction`` |
| ``POST /galaxy/party-account/v1/partyInteraction``       | ``createPartyInteraction`` |
| ``GET /galaxy/party-account/v1/syncRun``                 | ``listSyncRun``  |
| ``POST /galaxy/party-account/v1/syncRun``                | ``triggerSyncRun`` |
| ``GET /galaxy/party-account/v1/syncRun/{id}``            | ``getSyncRun``   |
| anything else                                            | TMF-shaped 404   |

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

from party_account import interactions, reads, resolution, sync_runs

__all__ = ["handler"]

#: ``(event, context) -> proxy-response`` — the shape of every tmf_handler.
_Handler = Callable[[dict[str, Any], Any], dict[str, Any]]

#: The base-path segments this router serves.
_BASE_PATHS = ("customerManagement", "partyManagement", "accountManagement")

#: The API version segment (``v5`` for the TMF base paths, ``v1`` for the
#: Galaxy extension) — skipped when matching the resource segments.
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

    # The three TMF base paths: /tmf-api/{base}/{version}/{resource}/{id}.
    for base in _BASE_PATHS:
        if base in segments:
            index = segments.index(base)
            rest = segments[index + 1 :]
            if rest and _VERSION_RE.match(rest[0]):
                rest = rest[1:]  # skip the API version segment (v5)
            if base == "customerManagement" and rest[:1] == ["customer"]:
                if len(rest) == 1 and method == "GET":
                    return reads.list_customer_handler
                if len(rest) == 2 and method == "GET":
                    return reads.get_customer_handler
            if base == "partyManagement" and rest[:1] == ["partyRole"]:
                if len(rest) == 1 and method == "GET":
                    return reads.list_party_role_handler
                if len(rest) == 2 and method == "GET":
                    return reads.get_party_role_handler
            if base == "accountManagement" and rest[:1] == ["account"]:
                if len(rest) == 1 and method == "GET":
                    return reads.list_account_handler
                if len(rest) == 2 and method == "GET":
                    return reads.get_account_handler
            return None

    # The marked Galaxy-extension base path:
    # /galaxy/party-account/{version}/{resource}/{id}.
    if "galaxy" in segments and "party-account" in segments:
        index = segments.index("galaxy")
        rest = segments[index + 2 :]
        if rest and _VERSION_RE.match(rest[0]):
            rest = rest[1:]  # skip the API version segment (v1)
        if not rest:
            return None
        resource, *tail = rest
        if resource == "reference" and len(tail) == 2 and method == "GET":
            return resolution.resolve_reference_by_external_id_handler
        if resource == "resolvePartyContext" and not tail and method == "POST":
            return resolution.resolve_party_context_handler
        if resource == "partyInteraction":
            if not tail and method == "GET":
                return interactions.list_party_interaction_handler
            if not tail and method == "POST":
                return interactions.create_party_interaction_handler
        if resource == "syncRun":
            if not tail and method == "GET":
                return sync_runs.list_sync_run_handler
            if not tail and method == "POST":
                return sync_runs.create_sync_run_handler
            if len(tail) == 1 and method == "GET":
                return sync_runs.get_sync_run_handler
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
