"""The email-capture simulator Lambda entry point — dispatch, auth gates and
handlers (task 7.1; contract › simulators/email-capture.yaml; ADR-0008
shape — the inventory simulator's precedent).

Two surfaces on one HTTP API:

1. **Capture API (``/v1/emails``)** — the ``capture`` transport's send
   endpoint + the captured-inbox reads. **API-key authenticated** (TM-1 —
   the endpoint is public, no VPC per §7, so the ``X-Api-Key`` IS the auth;
   the inventory simulator's ``apiKeyAuth`` precedent): the key lives only
   in Secrets Manager (``galaxy/dev/email-capture-simulator/api-key``), is
   read at run time, compared in **constant time**
   (:func:`hmac.compare_digest`) and is **never logged, echoed in responses
   or hard-coded** (V-7). A missing or wrong key is a vendor-style ``401``
   on **all three** capture ops. ``POST /v1/emails`` records exactly one
   message per transport send (closed payload — an unknown attribute is a
   vendor-style ``400``); under ``reject-all`` every capture is rejected
   with a vendor-style ``503`` and records nothing; under ``slow`` the
   response carries the configured latency.
2. **Control API (``/_sim/email``)** — admin-protected handler-side (Cognito
   JWT + the delivered ``admin`` role; no new Cedar policy): config
   (scenario ``happy``/``reject-all``/``slow`` + ``latencyMs``, mid-run
   switchable) and reset (the deterministic seed for tests). TMF-shaped
   control errors; ``Idempotency-Key`` required on the control commands.

The simulator publishes **no** hub events (the CPQ/inventory precedent).
"""

from __future__ import annotations

import hmac
import json
import os
import time
from collections.abc import Callable
from typing import Any

from galaxy_common.auth import Caller, current_caller
from galaxy_common.handler import TmfRequest, TmfResponse, tmf_handler
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from email_capture_simulator import deps
from email_capture_simulator.config import auth_config
from email_capture_simulator.store import SCENARIOS, get_store

__all__ = ["handler", "reset_api_key_cache"]

#: The API-key secret (Secrets Manager; TM-1 — the value lives ONLY here,
#: provisioned by CDK (task 8.2); never hard-coded, never logged, never
#: echoed — V-7).
API_KEY_SECRET_NAME = "galaxy/dev/email-capture-simulator/api-key"

#: The API-key cache TTL (seconds) — the secret is read at run time and
#: cached per warm environment (rotation is picked up within the TTL).
_API_KEY_CACHE_TTL_S = 300.0

_api_key_cache: tuple[str, float] | None = None

#: The latency cap (contract › SimConfig.latencyMs maximum).
_MAX_LATENCY_MS = 30000


def reset_api_key_cache() -> None:
    """Drop the cached API key (test teardown)."""
    global _api_key_cache
    _api_key_cache = None


# ---------------------------------------------------------------------------
# Auth gates
# ---------------------------------------------------------------------------


def _api_key() -> str:
    """The configured API key, read from Secrets Manager at run time (cached
    per warm environment; the value is **never logged** — V-7)."""
    global _api_key_cache
    cached = _api_key_cache
    if cached is not None and cached[1] > time.monotonic():
        return cached[0]
    secret_id = os.environ.get("SIM_API_KEY_SECRET_ARN", API_KEY_SECRET_NAME)
    response = deps.get_secrets().get_secret_value(SecretId=secret_id)
    value = str(response["SecretString"])
    _api_key_cache = (value, time.monotonic() + _API_KEY_CACHE_TTL_S)
    return value


def _require_api_key(request: TmfRequest) -> None:
    """The capture API's auth: the ``X-Api-Key`` header must match the
    Secrets-Manager value — **constant-time comparison** (V-7; never ``==``,
    a timing side channel). A missing or wrong key is a vendor-style 401 on
    every capture op; no state change."""
    supplied = request.headers.get("x-api-key", "")
    expected = _api_key()
    # V-7: hmac.compare_digest — never ``==`` (timing side channel).
    if not supplied or not hmac.compare_digest(expected, supplied):
        raise TmfApiError(
            TmfErrorKind.AUTHENTICATION,
            reason="missing or invalid X-Api-Key",
            message="The X-Api-Key header is missing or invalid",
        )


def _require_admin() -> Caller:
    """The control API's admin gate (the inventory/CPQ precedent —
    handler-side ``"admin" in caller.roles`` on the **verified**
    ``cognito:groups`` claim, fail closed; no Cedar call)."""
    caller = current_caller()
    if caller is None or "admin" not in caller.roles:
        raise TmfApiError(
            TmfErrorKind.AUTHORIZATION,
            reason="Forbidden",
            message="The admin role is required for this operation",
        )
    return caller


# ---------------------------------------------------------------------------
# Shared request helpers
# ---------------------------------------------------------------------------


def _vendor_400(message: str) -> TmfApiError:
    """The vendor-style 400 (the capture API's error shape is deliberately
    NOT TMF — the contract's VendorError; the TMF error body with
    non-empty code/reason validates against it)."""
    return TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput", message=message)


def _body(request: TmfRequest) -> dict[str, Any]:
    if request.json is None:
        raise _vendor_400("a JSON object body is required")
    return request.json


def _paging(request: TmfRequest) -> tuple[int, int]:
    raw_offset = request.query.get("offset", "0")
    raw_limit = request.query.get("limit", "50")
    try:
        offset = int(raw_offset)
        limit = int(raw_limit)
    except ValueError:
        raise _vendor_400("offset and limit must be integers") from None
    if offset < 0:
        raise _vendor_400("offset must be >= 0")
    if limit < 1 or limit > 1000:
        raise _vendor_400("limit must be between 1 and 1000")
    return offset, limit


def _apply_latency(config: dict[str, Any]) -> None:
    """The ``slow``/``latencyMs`` injection (the response carries the
    configured latency; the propagation-bound test tolerates it since email
    runs after commit)."""
    latency_ms = int(config.get("latencyMs") or 0)
    if latency_ms > 0:
        time.sleep(latency_ms / 1000.0)


# ---------------------------------------------------------------------------
# Capture API handlers
# ---------------------------------------------------------------------------

#: The closed capture payload (contract › EmailSendRequest —
#: additionalProperties: false; an unknown attribute is a vendor-style 400).
_CAPTURE_FIELDS = frozenset({"to", "from", "subject", "body", "correlationId"})


def _capture_core(request: TmfRequest) -> TmfResponse:
    """``POST /v1/emails`` — record exactly one message per transport send.

    Under ``reject-all`` every capture is rejected with a vendor-style 503
    and records **nothing** (the notifications component treats it as a
    retryable transport failure)."""
    _require_api_key(request)
    body = _body(request)
    unknown = sorted(set(body) - _CAPTURE_FIELDS)
    if unknown:
        raise _vendor_400(f"unknown attribute '{unknown[0]}' in email payload")
    to = body.get("to")
    subject = body.get("subject")
    email_body = body.get("body")
    if not isinstance(to, str) or not to:
        raise _vendor_400("'to' is required")
    if not isinstance(subject, str) or not subject:
        raise _vendor_400("'subject' is required")
    if not isinstance(email_body, str) or not email_body:
        raise _vendor_400("'body' is required")

    store = get_store()
    config = store.get_config()
    scenario = str(config.get("scenario", "happy"))
    if scenario == "reject-all":
        # The scripted rejection: records nothing.
        _apply_latency(config)
        raise TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="simulator scenario reject-all is active",
            message="The capture was rejected by the simulator scenario",
        )
    entry = store.record(
        {
            "to": to,
            "from": body.get("from"),
            "subject": subject,
            "body": email_body,
            "correlationId": body.get("correlationId"),
        }
    )
    _apply_latency(config)
    return TmfResponse(201, {"id": entry["id"], "receivedAt": entry["receivedAt"]})


def _list_core(request: TmfRequest) -> TmfResponse:
    """``GET /v1/emails`` — the tests'/demos' assertion surface (the inbox
    page, newest first, with the totals headers)."""
    _require_api_key(request)
    offset, limit = _paging(request)
    to = request.query.get("to")
    subject_contains = request.query.get("subjectContains")
    if subject_contains is not None and not subject_contains:
        raise _vendor_400("subjectContains must be non-empty")
    store = get_store()
    emails, total = store.list_emails(
        to=to, subject_contains=subject_contains, offset=offset, limit=limit
    )
    return TmfResponse(
        200,
        emails,
        headers={"X-Total-Count": str(total), "X-Result-Count": str(len(emails))},
    )


def _retrieve_core(request: TmfRequest) -> TmfResponse:
    """``GET /v1/emails/{id}`` — one captured email."""
    _require_api_key(request)
    email_id = request.path.rsplit("/", 1)[-1]
    store = get_store()
    email = store.get_email(email_id)
    if email is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND, message="Captured email not found")
    return TmfResponse(200, email)


# ---------------------------------------------------------------------------
# Control API handlers (admin-protected; TMF-shaped errors)
# ---------------------------------------------------------------------------


def _get_config_core(request: TmfRequest) -> TmfResponse:
    """``GET /_sim/email/config`` — the current configuration."""
    _require_admin()
    config = get_store().get_config()
    return TmfResponse(
        200, {"scenario": config.get("scenario"), "latencyMs": config.get("latencyMs")}
    )


def _set_config_core(request: TmfRequest) -> TmfResponse:
    """``POST /_sim/email/config`` — change the scenario / injected latency
    (mid-run switchable, no redeployment).

    Invalid configuration is a TMF-shaped 400 and the **previous
    configuration remains in effect** (the update never reaches the store).
    """
    _require_admin()
    idempotency_key = request.headers.get("idempotency-key", "")
    if not idempotency_key:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="MissingIdempotencyKey")
    body = _body(request)
    unknown = sorted(set(body) - {"scenario", "latencyMs"})
    if unknown:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="UnknownAttribute",
            message=f"unknown attribute '{unknown[0]}'",
        )
    if not body:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidValue",
            message="at least one configuration field is required",
        )
    updates: dict[str, Any] = {}
    if "scenario" in body:
        scenario = body["scenario"]
        if scenario not in SCENARIOS:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidValue",
                message=f"unknown scenario '{scenario}'; allowed: happy, reject-all, slow",
            )
        updates["scenario"] = scenario
    if "latencyMs" in body:
        latency = body["latencyMs"]
        if not isinstance(latency, int) or isinstance(latency, bool):
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidValue",
                message="latencyMs must be an integer",
            )
        if latency < 0 or latency > _MAX_LATENCY_MS:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidValue",
                message=f"latencyMs must be between 0 and {_MAX_LATENCY_MS}",
            )
        updates["latencyMs"] = latency
    config = get_store().set_config(updates)
    return TmfResponse(
        200, {"scenario": config["scenario"], "latencyMs": config["latencyMs"]}
    )


def _reset_core(request: TmfRequest) -> TmfResponse:
    """``POST /_sim/email/reset`` — the deterministic seed for tests (empty
    inbox + default config)."""
    _require_admin()
    idempotency_key = request.headers.get("idempotency-key", "")
    if not idempotency_key:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="MissingIdempotencyKey")
    get_store().reset()
    return TmfResponse(200, {"status": "reset", "defaultScenario": "happy"})


# ---------------------------------------------------------------------------
# The dispatch + the per-route tmf_handlers
# ---------------------------------------------------------------------------

#: ``(method, path-template) -> core`` — the contracted routes. The capture
#: ops are API-key authenticated (``exempt=True`` on the factory — the
#: factory's auth requirement is satisfied by the handler-side key check);
#: the control ops carry the Cognito JWT (``auth=``) + the admin gate.
_ROUTES: list[tuple[str, str, Any, bool]] = [
    ("POST", "/v1/emails", _capture_core, True),
    ("GET", "/v1/emails", _list_core, True),
    ("GET", "/v1/emails/{id}", _retrieve_core, True),
    ("GET", "/_sim/email/config", _get_config_core, False),
    ("POST", "/_sim/email/config", _set_config_core, False),
    ("POST", "/_sim/email/reset", _reset_core, False),
]


def _match(path: str, method: str) -> Any:
    """The core for ``(path, method)``, or None when no route."""
    segments = [segment for segment in path.split("/") if segment]
    for route_method, template, core, _api_key in _ROUTES:
        if route_method != method:
            continue
        template_segments = [segment for segment in template.split("/") if segment]
        if len(template_segments) != len(segments):
            continue
        matched = True
        for template_segment, segment in zip(template_segments, segments, strict=True):
            if template_segment.startswith("{") and template_segment.endswith("}"):
                continue
            if template_segment != segment:
                matched = False
                break
        if matched:
            return core
    return None


def _handler_for(core: Any, api_key_route: bool) -> Any:
    """The per-route ``tmf_handler`` (built once per warm environment)."""
    if api_key_route:
        # The capture ops: the factory's auth requirement is satisfied by
        # exempt=True — the handler-side constant-time key check IS the
        # authentication (TM-1/V-7; the endpoint is public, no VPC per §7).
        return tmf_handler(
            core, handler_name=f"email-capture.{core.__name__}", exempt=True
        )
    return tmf_handler(
        core, handler_name=f"email-capture.{core.__name__}", auth=auth_config()
    )


_HANDLERS: dict[tuple[str, str], Any] = {
    (method, template): _handler_for(core, api_key_route)
    for method, template, core, api_key_route in _ROUTES
}


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Lambda entry point: dispatch the request to its per-route handler.

    An unmatched route is answered directly — a vendor-style 404 (the
    capture API's error shape; it addresses no protected data)."""
    request_context = event.get("requestContext") if isinstance(event, dict) else None
    http = request_context.get("http") if isinstance(request_context, dict) else None
    path = str(http.get("path", "")) if isinstance(http, dict) else ""
    method = str(http.get("method", "")).upper() if isinstance(http, dict) else ""
    core_route = _match(path, method)
    if core_route is None:
        from galaxy_common.observability import (
            new_correlation_id,
            resolve_correlation_id,
        )

        raw_headers = event.get("headers") if isinstance(event, dict) else None
        lowered = (
            {str(k).lower(): str(v) for k, v in raw_headers.items()}
            if isinstance(raw_headers, dict)
            else {}
        )
        correlation_id = resolve_correlation_id(lowered) or new_correlation_id()
        body = {"code": "404", "reason": "not found"}
        return {
            "statusCode": 404,
            "body": json.dumps(body),
            "headers": {
                "x-correlation-id": correlation_id,
                "content-type": "application/json",
            },
        }
    wrapped: Callable[[dict[str, Any], Any], dict[str, Any]] = _HANDLERS[
        (method, _template_for(core_route))
    ]
    return wrapped(event, context)


def _template_for(core: Any) -> str:
    """The route template whose core is ``core`` (the handler table is keyed
    by template)."""
    for _method, template, route_core, _api_key in _ROUTES:
        if route_core is core:
            return template
    raise KeyError("unknown route core")  # pragma: no cover — dispatch total
