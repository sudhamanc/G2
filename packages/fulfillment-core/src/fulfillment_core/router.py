"""``build_router(profile)`` — the API-Gateway v2 proxy handler (design §4,
§15 — task 4.4).

Dispatch over the **disjoint** ``/v1/*`` (vendor) and ``/_sim/<sys>/*``
(control) prefixes — the two surfaces are **independent**: a request never
falls through to the other's gate (the TM-CPQ-04 precedent). The gate is
**per-operation**, not per-prefix:

- **Vendor surface** (``/v1/...``): the ``X-Api-Key`` constant-time check
  (``hmac.compare_digest`` against the Secrets-Manager value, cached per
  warm environment — rotation picked up within the TTL); missing/wrong →
  vendor ``401``, **no record, no state**. Vendor-style errors
  ``{error: {code, reason}}``; a malformed body answers the vendor 400
  shape **before** the shared parse (the TEST-NRM-2 precedent).
- **Control surface** (``/_sim/<sys>/...``): handler-side Cognito JWT
  (:func:`galaxy_common.auth.authenticate` — RS256 vs cached JWKS, ``iss``,
  ``token_use=access``, audience = the PKCE web client) + fail-closed
  per-operation ``admin`` check (``"admin" in caller.roles`` — the CPQ
  ``_require_admin`` precedent); missing/invalid → TMF ``401``, non-admin →
  TMF ``403``, both with **no state change**.

The 13 operations: accept / list / status / cancel (vendor) + config get/put,
scenarios, workTypes list/get, seed, reset, workRecords list/get (control).
"""

from __future__ import annotations

import base64
import hmac
import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from galaxy_common.auth import AuthConfig, Caller, current_caller
from galaxy_common.handler import TmfRequest, TmfResponse, tmf_handler
from galaxy_common.observability import get_correlation, resolve_correlation_id
from galaxy_common.tmf import TmfApiError, TmfErrorKind, tmf_error_response

from fulfillment_core import deps
from fulfillment_core.accept import accept_work, cancel_work_order, work_resource
from fulfillment_core.errors import VendorApiError, vendor_error_response
from fulfillment_core.history import (
    get_config,
    get_work_record,
    get_worktype,
    list_scenarios,
    list_work_records,
    list_worktypes,
    put_config,
    reset,
    seed,
)
from fulfillment_core.materialize import materialize
from fulfillment_core.profile import VendorProfile
from fulfillment_core.store import epoch_ms_now

__all__ = ["build_router"]

#: The API-key cache TTL (seconds) — the secret is read at run time and
#: cached per warm environment (rotation is picked up within the TTL).
_API_KEY_CACHE_TTL_S = 300.0

_api_key_cache: tuple[str, float] | None = None

_Core = Callable[[TmfRequest], TmfResponse]


def reset_api_key_cache() -> None:
    """Drop the cached API key (test teardown)."""
    global _api_key_cache
    _api_key_cache = None


def auth_config() -> AuthConfig:
    """The control API's handler-side JWT configuration (the delivered
    identity-access pattern — inert at build)."""
    issuer = os.environ.get("GALAXY_AUTH_ISSUER", "")
    jwks_url = os.environ.get("GALAXY_AUTH_JWKS_URL")
    if not jwks_url and issuer:
        jwks_url = f"{issuer.rstrip('/')}/.well-known/jwks.json"
    audience_raw = os.environ.get("GALAXY_AUTH_AUDIENCE", "")
    audience = tuple(part.strip() for part in audience_raw.split(",") if part.strip())
    return AuthConfig(issuer=issuer, audience=audience, jwks_url=jwks_url or "")


def _api_key() -> str:
    """The configured API key, read from Secrets Manager at run time (cached
    per warm environment; the value is never logged)."""
    global _api_key_cache
    cached = _api_key_cache
    if cached is not None and cached[1] > time.monotonic():
        return cached[0]
    secret_id = os.environ.get("SIM_API_KEY_SECRET_ARN", "")
    if not secret_id:
        raise RuntimeError("SIM_API_KEY_SECRET_ARN is required")
    response = deps.get_secrets().get_secret_value(SecretId=secret_id)
    value = str(response["SecretString"])
    _api_key_cache = (value, time.monotonic() + _API_KEY_CACHE_TTL_S)
    return value


def _api_key_ok(request: TmfRequest) -> bool:
    """The vendor surface's auth: the ``X-Api-Key`` header must match the
    Secrets-Manager value — **constant-time comparison** (never ``==``)."""
    supplied = request.headers.get("x-api-key", "")
    expected = _api_key()
    return bool(supplied) and hmac.compare_digest(expected, supplied)


def _require_admin() -> Caller:
    """The control API's admin gate (the CPQ precedent — handler-side
    ``"admin" in caller.roles`` on the **verified** ``cognito:groups`` claim,
    fail closed; no Cedar call)."""
    caller = current_caller()
    if caller is None or "admin" not in caller.roles:
        raise TmfApiError(
            TmfErrorKind.AUTHORIZATION,
            reason="Forbidden",
            message="The admin role is required for this operation",
        )
    return caller


def _vendor_guarded(core: _Core) -> _Core:
    """Wrap a vendor core: the ``X-Api-Key`` check first (401 — no record,
    no state), then the core with its ``VendorApiError`` mapped to the
    vendor error shape."""

    def wrapped(request: TmfRequest) -> TmfResponse:
        if not _api_key_ok(request):
            status, body = vendor_error_response(VendorApiError.unauthorized())
            return TmfResponse(status, body)
        try:
            return core(request)
        except VendorApiError as exc:
            status, body = vendor_error_response(exc)
            return TmfResponse(status, body)

    return wrapped


def _admin_guarded(core: _Core) -> _Core:
    """Wrap a control core: the fail-closed ``admin`` check (401/403 TMF-
    shaped, no state change), then the core."""

    def wrapped(request: TmfRequest) -> TmfResponse:
        _require_admin()
        return core(request)

    return wrapped


def _body(request: TmfRequest) -> dict[str, Any]:
    if request.json is None:
        raise VendorApiError.invalid_request("a JSON object body is required")
    return request.json


def _idempotency_key(request: TmfRequest) -> str:
    key = request.headers.get("idempotency-key", "")
    if not key:
        raise VendorApiError.invalid_request("Idempotency-Key is required")
    return key


def _int_param(
    query: dict[str, str], name: str, default: int, minimum: int, maximum: int
) -> int:
    raw = query.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise VendorApiError.invalid_request(f"{name} must be an integer") from None
    if value < minimum or value > maximum:
        raise VendorApiError.invalid_request(
            f"{name} must be between {minimum} and {maximum}"
        )
    return value


def _data_body_is_object(event: dict[str, Any]) -> bool:
    """True when the event body is absent/empty or a valid JSON object (the
    TEST-NRM-2 precedent — the data surface answers a malformed body with
    the vendor 400 shape before the shared parse's TMF 400)."""
    raw_body = event.get("body")
    if event.get("isBase64Encoded") and isinstance(raw_body, str):
        try:
            raw_body = base64.b64decode(raw_body).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return False
    if raw_body:
        try:
            parsed = json.loads(raw_body)
        except json.JSONDecodeError:
            return False
        return isinstance(parsed, dict)
    return True


def _query_int(
    name: str, query: dict[str, str], default: int, minimum: int, maximum: int
) -> int:
    raw = query.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{name} must be an integer",
        ) from None
    if value < minimum or value > maximum:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{name} must be between {minimum} and {maximum}",
        )
    return value


def _query_enum(name: str, value: str | None, allowed: frozenset[str]) -> str | None:
    if value is None:
        return None
    if value not in allowed:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{name} must be one of: {', '.join(sorted(allowed))}",
        )
    return value


@dataclass(frozen=True)
class Router:
    """The built router (``.handler`` is the Lambda entry point)."""

    profile: VendorProfile
    handler: Callable[[dict[str, Any], Any], dict[str, Any]]


def build_router(profile: VendorProfile) -> Router:
    """Build the router for one simulator profile (13 operations)."""
    store_provider = deps.get_store

    def now_provider() -> int:
        # Read at call time (a test seam monkeypatches the module global).
        return epoch_ms_now()

    # -- vendor cores ---------------------------------------------------------

    def _accept(request: TmfRequest) -> TmfResponse:
        key = _idempotency_key(request)
        body = _body(request)
        config = store_provider().get_config() or {}
        # TEST-FS-3: read the correlation id the handler factory resolved —
        # ``tmf_handler`` activates the context before the core — so the id
        # recorded on the work is the **same** id echoed on the response
        # header, including the invalid-inbound-value path (the factory
        # substitutes one fresh id; re-resolving here would generate a second
        # one). The header fallback keeps the core correct when it runs
        # outside a handler (no active context).
        ctx = get_correlation()
        correlation_id = (
            ctx.correlation_id
            if ctx is not None
            else resolve_correlation_id(request.headers)
        )
        outcome = accept_work(
            profile,
            store_provider(),
            body=body,
            idempotency_key=key,
            correlation_id=correlation_id,
            config=config,
            now_ms=now_provider(),
        )
        return TmfResponse(outcome.status, outcome.body)

    def _list(request: TmfRequest) -> TmfResponse:
        query = request.query
        status_filter = _query_enum(
            "status",
            query.get("status"),
            frozenset(profile.status_vocabulary),
        )
        offset = _int_param(query, "offset", 0, 0, 1_000_000)
        limit = _int_param(query, "limit", 50, 1, 1000)
        now = now_provider()
        works = _scan_works(store_provider())
        items: list[tuple[int, dict[str, Any]]] = []
        for work in works:
            status = materialize(work, now)
            if status_filter and status != status_filter:
                continue
            if (
                query.get("orderItemRef")
                and work.get("orderItemRef") != query["orderItemRef"]
            ):
                continue
            if query.get("siteRef") and work.get("siteRef") != query["siteRef"]:
                continue
            if query.get("workType") and work.get("workType") != query["workType"]:
                continue
            items.append(
                (int(work.get("acceptedAt") or 0), work_resource(profile, work, now))
            )
        items.sort(key=lambda pair: pair[0], reverse=True)  # newest first
        total = len(items)
        page = [body for _, body in items[offset : offset + limit]]
        return TmfResponse(
            200,
            {profile.collection_body_key: page},
            {"X-Total-Count": str(total), "X-Result-Count": str(len(page))},
        )

    def _status(request: TmfRequest) -> TmfResponse:
        work_id = request.path.rsplit("/", 1)[-1]
        work = store_provider().get_work(work_id)
        if work is None:
            raise VendorApiError.not_found(f"Work {work_id} does not exist")
        return TmfResponse(200, work_resource(profile, work, now_provider()))

    def _cancel(request: TmfRequest) -> TmfResponse:
        key = _idempotency_key(request)
        body = _body(request)
        outcome = cancel_work_order(
            profile,
            store_provider(),
            body=body,
            idempotency_key=key,
            now_ms=now_provider(),
        )
        return TmfResponse(outcome.status, outcome.body)

    # -- control cores ----------------------------------------------------------

    def _get_config(request: TmfRequest) -> TmfResponse:
        _require_admin()
        return TmfResponse(
            200, get_config(store_provider(), fields=request.query.get("fields"))
        )

    def _put_config(request: TmfRequest) -> TmfResponse:
        _require_admin()
        if request.json is None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="a JSON object body is required",
            )
        return TmfResponse(200, put_config(store_provider(), request.json))

    def _list_scenarios(request: TmfRequest) -> TmfResponse:
        _require_admin()
        return TmfResponse(
            200,
            {
                "scenarios": list_scenarios(
                    store_provider(), fields=request.query.get("fields")
                )
            },
        )

    def _list_worktypes(request: TmfRequest) -> TmfResponse:
        _require_admin()
        items = list_worktypes(store_provider(), fields=request.query.get("fields"))
        return TmfResponse(
            200,
            {"workTypes": items},
            {"X-Total-Count": str(len(items)), "X-Result-Count": str(len(items))},
        )

    def _get_worktype(request: TmfRequest) -> TmfResponse:
        _require_admin()
        name = request.path.rsplit("/", 1)[-1]
        item = get_worktype(store_provider(), name, fields=request.query.get("fields"))
        if item is None:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                reason="NotFound",
                message=f"Work type {name} does not exist",
            )
        return TmfResponse(200, item)

    def _seed(request: TmfRequest) -> TmfResponse:
        _require_admin()
        from fulfillment_core.seed_data import default_config

        result = seed(store_provider(), profile, default_config=default_config())
        return TmfResponse(
            200,
            {
                "seeded": result["seeded"],
                "workTypes": result["workTypes"],
                "scenarios": result["scenarios"],
            },
        )

    def _reset(request: TmfRequest) -> TmfResponse:
        _require_admin()
        from fulfillment_core.seed_data import default_config

        result = reset(store_provider(), profile, default_config=default_config())
        return TmfResponse(
            200, {"reset": result["reset"], "clearedRecords": result["clearedRecords"]}
        )

    def _list_records(request: TmfRequest) -> TmfResponse:
        _require_admin()
        query = request.query
        kind = _query_enum(
            "kind",
            query.get("kind"),
            frozenset({"activate", "terminate", "amend", "cancel"}),
        )
        status = _query_enum(
            "status",
            query.get("status"),
            frozenset(
                {
                    "pending",
                    "received",
                    "scheduled",
                    "in-progress",
                    "completed",
                    "failed",
                    "cancelled",
                    "rejected",
                }
            ),
        )
        raw_filters: dict[str, str | None] = {
            "kind": kind,
            "status": status,
            "orderItemRef": query.get("orderItemRef"),
            "siteRef": query.get("siteRef"),
            "scenario": _query_enum(
                "scenario",
                query.get("scenario"),
                frozenset(
                    {
                        "happy-path",
                        "partial-failure",
                        "timeout",
                        "late-callback",
                        "rejection-after-accept",
                        "fail-first-succeeds-on-retry",
                    }
                ),
            ),
        }
        filters = {key: value for key, value in raw_filters.items() if value}
        offset = _query_int("offset", query, 0, 0, 1_000_000)
        limit = _query_int("limit", query, 50, 1, 1000)
        items, total = list_work_records(
            store_provider(),
            filters=filters,
            offset=offset,
            limit=limit,
            fields=query.get("fields"),
        )
        return TmfResponse(
            200,
            {"workRecords": items},
            {"X-Total-Count": str(total), "X-Result-Count": str(len(items))},
        )

    def _get_record(request: TmfRequest) -> TmfResponse:
        _require_admin()
        record_id = request.path.rsplit("/", 1)[-1]
        item = get_work_record(store_provider(), record_id, now_ms=now_provider())
        if item is None:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                reason="NotFound",
                message=f"Record {record_id} does not exist",
            )
        return TmfResponse(200, item)

    # -- route table (disjoint prefixes; the gate is per-operation) --------------

    base = profile.control_base
    vendor_routes: dict[tuple[str, str], _Core] = {
        ("POST", profile.accept_path): _vendor_guarded(_accept),
        ("GET", profile.accept_path): _vendor_guarded(_list),
        ("GET", profile.status_path): _vendor_guarded(_status),
        ("POST", profile.cancel_path): _vendor_guarded(_cancel),
    }
    control_routes: dict[tuple[str, str], _Core] = {
        ("GET", f"{base}/config"): _admin_guarded(_get_config),
        ("PUT", f"{base}/config"): _admin_guarded(_put_config),
        ("GET", f"{base}/scenarios"): _admin_guarded(_list_scenarios),
        ("GET", f"{base}/workTypes"): _admin_guarded(_list_worktypes),
        ("GET", f"{base}/workTypes/{{name}}"): _admin_guarded(_get_worktype),
        ("POST", f"{base}/seed"): _admin_guarded(_seed),
        ("POST", f"{base}/reset"): _admin_guarded(_reset),
        ("GET", f"{base}/workRecords"): _admin_guarded(_list_records),
        ("GET", f"{base}/workRecords/{{id}}"): _admin_guarded(_get_record),
    }

    def _match(method: str, path: str) -> tuple[tuple[str, str] | None, bool]:
        """``(route_key, is_vendor)`` for ``(method, path)``, or ``(None,
        False)`` when no route matches. The two surfaces are **independent**
        — a request never falls through to the other's gate."""
        for route_key in vendor_routes:
            route_method, pattern = route_key
            if route_method == method and _matches(pattern, path):
                return route_key, True
        for route_key in control_routes:
            route_method, pattern = route_key
            if route_method == method and _matches(pattern, path):
                return route_key, False
        return None, False

    # The per-route tmf_handlers (built once per warm environment, keyed by
    # the route pattern — never per concrete path).
    wrapped: dict[tuple[str, str], Callable[[dict[str, Any], Any], dict[str, Any]]] = {}

    def _wrapped(
        route_key: tuple[str, str], core: _Core, *, is_vendor: bool
    ) -> Callable[[dict[str, Any], Any], dict[str, Any]]:
        cached = wrapped.get(route_key)
        if cached is not None:
            return cached
        if is_vendor:
            # The vendor endpoints are API-key authenticated inside the core
            # (the factory's auth requirement is satisfied by exempt=True —
            # the key check is the authentication, code-reviewed against §8.6).
            built = tmf_handler(
                core,
                handler_name=f"{profile.system_id}-sim.{route_key[0].lower()}",
                exempt=True,
            )
        else:
            built = tmf_handler(
                core,
                handler_name=f"{profile.system_id}-sim{route_key[1].replace('/', '.')}",
                auth=auth_config(),
            )
        wrapped[route_key] = built
        return built

    def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
        """Lambda entry point: dispatch the request to its per-route handler."""
        if not isinstance(event, dict):
            status, body = tmf_error_response(TmfApiError(TmfErrorKind.VALIDATION))
            return _proxy_response(status, body, "")
        request_context = event.get("requestContext")
        http = (
            request_context.get("http") if isinstance(request_context, dict) else None
        )
        method = str(http.get("method", "")).upper() if isinstance(http, dict) else ""
        path = str(http.get("path", "")) if isinstance(http, dict) else ""
        raw_headers = event.get("headers")
        headers = (
            {str(key).lower(): str(value) for key, value in raw_headers.items()}
            if isinstance(raw_headers, dict)
            else {}
        )

        route_key, is_vendor = _match(method, path)
        if route_key is None:
            from galaxy_common.observability import new_correlation_id

            status, body = tmf_error_response(TmfApiError(TmfErrorKind.NOT_FOUND))
            correlation_id = resolve_correlation_id(headers) or new_correlation_id()
            return _proxy_response(status, body, correlation_id)

        if is_vendor and not _data_body_is_object(event):
            # TEST-NRM-2 (m-0808): the data surface answers a malformed body
            # with the vendor 400 shape, before the shared parse's TMF 400.
            from galaxy_common.observability import new_correlation_id

            correlation_id = resolve_correlation_id(headers) or new_correlation_id()
            status, body = vendor_error_response(
                VendorApiError.invalid_request("a JSON object body is required")
            )
            return _proxy_response(status, body, correlation_id)

        core = (vendor_routes if is_vendor else control_routes)[route_key]
        built = _wrapped(route_key, core, is_vendor=is_vendor)
        return built(event, context)

    return Router(profile=profile, handler=handler)


def _matches(pattern: str, path: str) -> bool:
    """Exact match, or a single-segment ``{id}``/``{name}`` substitution."""
    if "{" not in pattern:
        return pattern == path
    prefix = pattern.partition("{")[0]
    if not path.startswith(prefix):
        return False
    segment = path[len(prefix) :]
    return bool(segment) and "/" not in segment


def _scan_works(store: Any) -> list[dict[str, Any]]:
    """The ``WORK#`` items (demo scale — the listing materializes per item,
    then filters/paginates; design §6)."""
    result: list[dict[str, Any]] = store.scan_works()
    return result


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
