"""The inventory simulator Lambda entry point — dispatch, auth gates and
handlers (design §9 — tasks 7.1–7.3).

The stack wires every contract route of ``galaxy-dev-inventory-simulator`` to
**one** Lambda whose handler is ``inventory_simulator.router.handler``. Two
surfaces on one HTTP API:

1. **Inventory endpoints (the hub's call target)** — TMF637/638/639 v4 shapes,
   API-key auth (``X-Api-Key``; the value lives only in Secrets Manager; the
   comparison is **constant-time** — :func:`hmac.compare_digest`, tm-5/TM-IS-05;
   a missing or wrong key is a TMF-shaped 401):
   ``POST`` (apply — create-or-update keyed on the order item reference,
   idempotent on ``Idempotency-Key``), ``GET /{id}`` (retrieve / the polling
   target), ``PATCH /{id}`` (merge-patch, published for TMF conformance).
2. **Control API (``/_sim/inventory``)** — admin-protected handler-side
   (Cognito JWT + the delivered ``admin`` role; no new Cedar policy): config,
   scenario selection, update history, items, reset.

The simulator publishes **no** hub events (CPQ precedent): confirmations go
through the response or the signed callback only.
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
from galaxy_common.observability import (
    get_correlation,
    new_correlation_id,
    resolve_correlation_id,
)
from galaxy_common.tmf import TmfApiError, TmfErrorKind, tmf_error_response

from inventory_simulator import apply, callback, deps, domain, url_guard
from inventory_simulator.config import auth_config
from inventory_simulator.store import InventorySimulatorStore

__all__ = ["handler", "reset_api_key_cache"]

#: The API key secret (Secrets Manager; the registry entry's auth).
API_KEY_SECRET_NAME = "galaxy/dev/inventory-simulator/api-key"

#: The API-key cache TTL (seconds) — the secret is read at run time and
#: cached per warm environment (rotation is picked up within the TTL).
_API_KEY_CACHE_TTL_S = 300.0

_api_key_cache: tuple[str, float] | None = None

#: The seeded default config (design §9 — reset restores it).
DEFAULT_CONFIG: dict[str, Any] = {
    "scenario": "happy-path",
    "seed": "demo-seed-1",
    "latencyMs": 50,
    "failureRate": 0.0,
    "callbackDelayMs": 2000,
    "completionMode": "sync",
    "callbackUrl": None,
}

#: The TMF target paths (the registry entry's operation target).
_TMF_PATHS: dict[str, str] = {
    "product": "/tmf-api/productInventory/v4/product",
    "service": "/tmf-api/serviceInventory/v4/service",
    "resource": "/tmf-api/resourceInventoryManagement/v4/resource",
}

#: The control API's closed config-update keys (contract ›
#: SimulatorConfigUpdate — additionalProperties false).
_CONFIG_MUTABLE_KEYS = frozenset(
    {
        "scenario",
        "seed",
        "latencyMs",
        "failureRate",
        "callbackDelayMs",
        "completionMode",
        "callbackUrl",
    }
)


def reset_api_key_cache() -> None:
    """Drop the cached API key (test teardown)."""
    global _api_key_cache
    _api_key_cache = None


# ---------------------------------------------------------------------------
# Auth gates
# ---------------------------------------------------------------------------


def _api_key() -> str:
    """The configured API key, read from Secrets Manager at run time (cached
    per warm environment; the value is never logged)."""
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
    """The data endpoints' auth: the ``X-Api-Key`` header must match the
    Secrets-Manager value — **constant-time comparison** (tm-5/TM-IS-05).
    A missing or wrong key is a TMF-shaped 401; no state change."""
    supplied = request.headers.get("x-api-key", "")
    expected = _api_key()
    # tm-5: hmac.compare_digest — never ``==`` (timing side channel).
    if not supplied or not hmac.compare_digest(expected, supplied):
        raise TmfApiError(
            TmfErrorKind.AUTHENTICATION,
            reason="Unauthorized",
            message="A valid API key is required",
        )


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


# ---------------------------------------------------------------------------
# Shared request helpers
# ---------------------------------------------------------------------------


def _body(request: TmfRequest) -> dict[str, Any]:
    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="a JSON object body is required",
        )
    return request.json


def _paging(request: TmfRequest) -> tuple[int, int]:
    raw_offset = request.query.get("offset", "0")
    raw_limit = request.query.get("limit", "50")
    try:
        offset = int(raw_offset)
        limit = int(raw_limit)
    except ValueError:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="offset and limit must be integers",
        ) from None
    if offset < 0:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="offset must be >= 0",
        )
    if limit < 1 or limit > 1000:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="limit must be between 1 and 1000",
        )
    return offset, limit


def _fields(request: TmfRequest) -> list[str]:
    raw = request.query.get("fields", "")
    return [part.strip() for part in raw.split(",") if part.strip()]


def _select_fields(
    item: dict[str, Any], fields: list[str], allowlist: frozenset[str]
) -> dict[str, Any]:
    if not fields:
        return item
    for field in fields:
        if field not in allowlist:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"'{field}' is not a selectable attribute",
            )
    return {key: value for key, value in item.items() if key in fields}


# ---------------------------------------------------------------------------
# Config resource projection
# ---------------------------------------------------------------------------

_CONFIG_RESOURCE_FIELDS = (
    "scenario",
    "seed",
    "latencyMs",
    "failureRate",
    "callbackDelayMs",
    "completionMode",
    "callbackUrl",
    "updateCounter",
)


def _load_config(store: InventorySimulatorStore) -> dict[str, Any]:
    """The current config, seeding first when the store is unseeded."""
    config = store.get_config()
    if config is None:
        store.put_config_if_absent(dict(DEFAULT_CONFIG))
        config = store.get_config()
    if config is None:  # pragma: no cover — put_config_if_absent always creates
        raise TmfApiError(TmfErrorKind.DOWNSTREAM_UNAVAILABLE)
    return config


def _config_resource(config: dict[str, Any]) -> dict[str, Any]:
    """Project the stored config onto the contract's ``SimulatorConfig`` —
    the API key value is **never** returned (only ``apiKeyConfigured``; the
    stack always provisions the key secret)."""
    resource: dict[str, Any] = {key: config.get(key) for key in _CONFIG_RESOURCE_FIELDS}
    resource["apiKeyConfigured"] = True
    return resource


# ---------------------------------------------------------------------------
# Inventory endpoint handlers (the hub's call target)
# ---------------------------------------------------------------------------


def _apply_core(inventory_type: str) -> Callable[[TmfRequest], TmfResponse]:
    def core(request: TmfRequest) -> TmfResponse:
        _require_api_key(request)
        idempotency_key = request.headers.get("idempotency-key", "")
        if not idempotency_key:
            raise TmfApiError(TmfErrorKind.VALIDATION, reason="MissingIdempotencyKey")
        body = _body(request)
        # REV-IS-6 (m-0217 class): use the correlation id the tmf_handler
        # factory resolved and validated for this request (a malformed
        # inbound header is substituted, never echoed) — never the raw
        # header value.
        correlation = get_correlation()
        correlation_id = correlation.correlation_id if correlation else ""
        outcome = apply.apply_update(
            inventory_type,
            body,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            callback_sender=_callback_sender,
        )
        return TmfResponse(outcome.status, outcome.body)

    return core


def _callback_sender(payload: dict[str, Any], delay_s: float) -> None:
    """The apply path's callback seam: read the configured callbackUrl and
    send the signed confirmation (the url_guard re-runs at send — TM-IS-03)."""
    store = deps.get_store()
    config = _load_config(store)
    callback_url = config.get("callbackUrl")
    if not callback_url:
        return
    callback.send_signed_callback(callback_url=str(callback_url), payload=payload)


def _retrieve_core(inventory_type: str) -> Callable[[TmfRequest], TmfResponse]:
    def core(request: TmfRequest) -> TmfResponse:
        _require_api_key(request)
        item_id = _path_id(request, inventory_type)
        store = deps.get_store()
        item = store.get_item(inventory_type, item_id)
        if item is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        return TmfResponse(200, item)

    return core


def _patch_core(inventory_type: str) -> Callable[[TmfRequest], TmfResponse]:
    def core(request: TmfRequest) -> TmfResponse:
        _require_api_key(request)
        item_id = _path_id(request, inventory_type)
        patch = _body(request)
        store = deps.get_store()
        item = store.get_item(inventory_type, item_id)
        if item is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        # Merge-patch (application/merge-patch+json): shallow merge of the
        # patch's members (null removes — the merge-patch convention).
        merged = dict(item)
        for key, value in patch.items():
            if key in ("id", "pk", "sk", "entity", "ttl", "created_at"):
                continue  # server-managed
            if value is None:
                merged.pop(key, None)
            else:
                merged[key] = value
        merged["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        store.put_item(inventory_type, merged)
        return TmfResponse(200, merged)

    return core


def _path_id(request: TmfRequest, inventory_type: str) -> str:
    """The ``{id}`` segment of the family's TMF path."""
    base = _TMF_PATHS[inventory_type]
    prefix = base + "/"
    if request.path.startswith(prefix):
        item_id = request.path[len(prefix) :].split("/")[0]
        if item_id:
            return item_id
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


# ---------------------------------------------------------------------------
# Control API handlers (admin-protected)
# ---------------------------------------------------------------------------


def _get_config_core(request: TmfRequest) -> TmfResponse:
    _require_admin()
    store = deps.get_store()
    return TmfResponse(200, _config_resource(_load_config(store)))


def _put_config_core(request: TmfRequest) -> TmfResponse:
    _require_admin()
    body = _body(request)
    for key in body:
        if key not in _CONFIG_MUTABLE_KEYS:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"'{key}' is not a configurable field",
            )
    store = deps.get_store()
    _load_config(store)  # seed on first access
    updates: dict[str, Any] = {}
    if "scenario" in body:
        scenario = body["scenario"]
        if scenario not in domain.SCENARIOS:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=(
                    f"Unknown scenario '{scenario}'; expected one of "
                    + ", ".join(domain.SCENARIOS)
                ),
            )
        updates["scenario"] = scenario
    if "seed" in body:
        seed = body["seed"]
        if not isinstance(seed, str) or not seed:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="seed must be a non-empty string",
            )
        updates["seed"] = seed
    for numeric in ("latencyMs", "callbackDelayMs"):
        if numeric in body:
            value = body[numeric]
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise TmfApiError(
                    TmfErrorKind.VALIDATION,
                    reason="InvalidInput",
                    message=f"{numeric} must be a non-negative integer",
                )
            updates[numeric] = value
    if "failureRate" in body:
        value = body["failureRate"]
        if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not (0.0 <= float(value) <= 1.0)
        ):
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="failureRate must be between 0 and 1",
            )
        updates["failureRate"] = float(value)
    if "completionMode" in body:
        mode = body["completionMode"]
        if mode not in ("sync", "callback"):
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="completionMode must be 'sync' or 'callback'",
            )
        updates["completionMode"] = mode
    if "callbackUrl" in body:
        url = body["callbackUrl"]
        if url is not None:
            # TM-IS-03: the url_guard at config-write — fail closed (the
            # previous config stays in effect on a 400).
            url_guard.validate_callback_url(str(url))
        updates["callbackUrl"] = url
    if updates:
        store.put_config(updates)
    return TmfResponse(200, _config_resource(_load_config(store)))


def _list_scenarios_core(request: TmfRequest) -> TmfResponse:
    _require_admin()
    catalogue = domain.scenario_catalogue()
    resources = [
        {"name": info.name, "description": info.description} for info in catalogue
    ]
    return TmfResponse(
        200,
        resources,
        headers={
            "X-Total-Count": str(len(resources)),
            "X-Result-Count": str(len(resources)),
        },
    )


def _select_scenario_core(request: TmfRequest) -> TmfResponse:
    _require_admin()
    body = _body(request)
    for key in body:
        if key != "scenario":
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"'{key}' is not a selectable field",
            )
    scenario = body.get("scenario")
    if scenario not in domain.SCENARIOS:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=(
                f"Unknown scenario '{scenario}'; expected one of "
                + ", ".join(domain.SCENARIOS)
            ),
        )
    store = deps.get_store()
    _load_config(store)
    store.put_config({"scenario": scenario})
    return TmfResponse(200, _config_resource(_load_config(store)))


_UPDATE_RESOURCE_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "inventoryType",
        "action",
        "orderId",
        "orderItemId",
        "siteId",
        "idempotencyKey",
        "state",
        "scenario",
        "attempts",
        "requestPayload",
        "responseStatus",
        "response",
        "confirmedAt",
        "callbackDeliveredAt",
        "createdAt",
        "updatedAt",
    }
)


def _update_resource(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": record["id"],
        "href": f"/_sim/inventory/updates/{record['id']}",
        "@type": "InventoryUpdateRecord",
        "inventoryType": record.get("inventoryType"),
        "action": record.get("action"),
        "orderId": record.get("orderId"),
        "orderItemId": record.get("orderItemId"),
        "siteId": record.get("siteId"),
        "idempotencyKey": record.get("idempotencyKey"),
        "state": record.get("state"),
        "scenario": record.get("scenario"),
        "attempts": record.get("attempts", 0),
        "requestPayload": record.get("requestPayload"),
        "responseStatus": record.get("responseStatus"),
        "response": record.get("response"),
        "confirmedAt": record.get("confirmedAt"),
        "callbackDeliveredAt": record.get("callbackDeliveredAt"),
        "createdAt": record.get("createdAt"),
        "updatedAt": record.get("updatedAt"),
    }


def _list_updates_core(request: TmfRequest) -> TmfResponse:
    _require_admin()
    offset, limit = _paging(request)
    fields = _fields(request)
    store = deps.get_store()
    records, total = store.list_updates(
        order_id=request.query.get("orderId"),
        order_item_id=request.query.get("orderItemId"),
        state=request.query.get("state"),
        offset=offset,
        limit=limit,
    )
    resources = [
        _select_fields(_update_resource(record), fields, _UPDATE_RESOURCE_FIELDS)
        for record in records
    ]
    return TmfResponse(
        200,
        resources,
        headers={
            "X-Total-Count": str(total),
            "X-Result-Count": str(len(resources)),
        },
    )


def _get_update_core(request: TmfRequest) -> TmfResponse:
    _require_admin()
    update_id = request.path.rsplit("/", 1)[-1]
    store = deps.get_store()
    record = store.get_update(update_id)
    if record is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    fields = _fields(request)
    return TmfResponse(
        200, _select_fields(_update_resource(record), fields, _UPDATE_RESOURCE_FIELDS)
    )


def _list_items_core(request: TmfRequest) -> TmfResponse:
    _require_admin()
    offset, limit = _paging(request)
    store = deps.get_store()
    items, total = store.list_items(
        inventory_type=request.query.get("inventoryType"),
        order_id=request.query.get("orderId"),
        order_item_id=request.query.get("orderItemId"),
        offset=offset,
        limit=limit,
    )
    return TmfResponse(
        200,
        items,
        headers={
            "X-Total-Count": str(total),
            "X-Result-Count": str(len(items)),
        },
    )


def _reset_core(request: TmfRequest) -> TmfResponse:
    _require_admin()
    store = deps.get_store()
    store.delete_all()
    store.restore_config(dict(DEFAULT_CONFIG))
    return TmfResponse(200, _config_resource(_load_config(store)))


# ---------------------------------------------------------------------------
# Route dispatch
# ---------------------------------------------------------------------------

_Handler = Callable[[TmfRequest], TmfResponse]

#: The data endpoints (API-key auth; ``exempt=True`` on the factory — the
#: API-key check inside the core is their authentication).
_DATA_HANDLERS: dict[tuple[str, str], _Handler] = {}
for _type, _base in _TMF_PATHS.items():
    _DATA_HANDLERS[("POST", _base)] = _apply_core(_type)
    _DATA_HANDLERS[("GET", _base + "/{id}")] = _retrieve_core(_type)
    _DATA_HANDLERS[("PATCH", _base + "/{id}")] = _patch_core(_type)

#: The control API endpoints (admin JWT).
_CONTROL_HANDLERS: dict[tuple[str, str], _Handler] = {
    ("GET", "/_sim/inventory/config"): _get_config_core,
    ("PUT", "/_sim/inventory/config"): _put_config_core,
    ("GET", "/_sim/inventory/scenarios"): _list_scenarios_core,
    ("PUT", "/_sim/inventory/scenario"): _select_scenario_core,
    ("GET", "/_sim/inventory/updates"): _list_updates_core,
    ("GET", "/_sim/inventory/updates/{id}"): _get_update_core,
    ("GET", "/_sim/inventory/items"): _list_items_core,
    ("POST", "/_sim/inventory/reset"): _reset_core,
}


def _match(
    method: str, path: str
) -> tuple[_Handler | None, bool, tuple[str, str] | None]:
    """``(handler, is_data_endpoint, route_key)`` for ``(method, path)``, or
    ``(None, False, None)`` when no route matches. The ``route_key`` is the
    **route pattern** (not the concrete path) — the wrapped handlers are
    cached per pattern, never per item id."""
    for (route_method, route_path), handler in _DATA_HANDLERS.items():
        if route_method != method:
            continue
        if route_path.endswith("/{id}"):
            # Strip only the ``{id}`` member — the trailing slash stays, so
            # the segment after it is the item id (no leading slash).
            prefix = route_path[: -len("{id}")]
            if path.startswith(prefix):
                segment = path[len(prefix) :]
                if segment and "/" not in segment:
                    return handler, True, (route_method, route_path)
        elif path == route_path:
            return handler, True, (route_method, route_path)
    for (route_method, route_path), handler in _CONTROL_HANDLERS.items():
        if route_method == method:
            if route_path.endswith("/{id}"):
                prefix = route_path[: -len("{id}")]
                if path.startswith(prefix):
                    segment = path[len(prefix) :]
                    if segment and "/" not in segment:
                        return handler, False, (route_method, route_path)
            elif path == route_path:
                return handler, False, (route_method, route_path)
    return None, False, None


# The per-route tmf_handlers (built once per warm environment, keyed by the
# route pattern — never per concrete path).
_wrapped: dict[tuple[str, str], Callable[[dict[str, Any], Any], dict[str, Any]]] = {}


def _wrapped_handler(
    route_key: tuple[str, str], handler: _Handler, *, is_data: bool
) -> Callable[[dict[str, Any], Any], dict[str, Any]]:
    cached = _wrapped.get(route_key)
    if cached is not None:
        return cached
    if is_data:
        # The data endpoints are API-key authenticated inside the core (the
        # factory's auth requirement is satisfied by exempt=True — the key
        # check is the authentication, code-reviewed against §8.6).
        wrapped = tmf_handler(
            handler, handler_name=f"simulator.{route_key[0].lower()}", exempt=True
        )
    else:
        wrapped = tmf_handler(
            handler,
            handler_name=f"simulator{route_key[1].replace('/', '.')}",
            auth=auth_config(),
        )
    _wrapped[route_key] = wrapped
    return wrapped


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
    """Lambda entry point: dispatch the request to its per-route handler."""
    if not isinstance(event, dict):
        status, body = tmf_error_response(TmfApiError(TmfErrorKind.VALIDATION))
        return _proxy_response(status, body, new_correlation_id())
    request_context = event.get("requestContext")
    http = request_context.get("http") if isinstance(request_context, dict) else None
    method = str(http.get("method", "")).upper() if isinstance(http, dict) else ""
    path = str(http.get("path", "")) if isinstance(http, dict) else ""
    raw_headers = event.get("headers")
    headers = (
        {str(key).lower(): str(value) for key, value in raw_headers.items()}
        if isinstance(raw_headers, dict)
        else {}
    )

    route_handler, is_data, route_key = _match(method, path)
    if route_handler is None or route_key is None:
        status, body = tmf_error_response(TmfApiError(TmfErrorKind.NOT_FOUND))
        correlation_id = resolve_correlation_id(headers) or new_correlation_id()
        return _proxy_response(status, body, correlation_id)

    wrapped = _wrapped_handler(route_key, route_handler, is_data=is_data)
    return wrapped(event, context)
