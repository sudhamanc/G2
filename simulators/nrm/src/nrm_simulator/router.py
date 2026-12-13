"""The NRM simulator Lambda entry point — dispatch, auth gates and handlers
(design §9 — tasks 7.1–7.2).

The stack wires every contract route of ``galaxy-dev-nrm-simulator`` to **one**
Lambda whose handler is ``nrm_simulator.router.handler``. Two surfaces on one
HTTP API:

1. **Vendor data API (``/v1/...``)** — the hub's call target. API-key auth
   (``X-Api-Key``; the value lives only in Secrets Manager; the comparison is
   **constant-time** — :func:`hmac.compare_digest`; a missing or wrong key is
   a vendor-style 401). Deliberately **vendor-style** (its own shapes,
   vendor-style errors ``{error: {code, reason}}``): billing accounts
   (list/get), charge start (``POST /v1/charges``, idempotent on
   ``Idempotency-Key``), charge stop (``POST /v1/charge-stops``, idempotent),
   charge status (``GET /v1/charges/{id}`` — the hub's poll target) and a
   paginated charge listing.
2. **Control API (``/_sim/nrm``)** — admin-protected handler-side (Cognito JWT
   + the delivered ``admin`` role; no new Cedar policy): config (get/put),
   scenario catalogue, seed, reset and the charge history. TMF-shaped errors.

The simulator publishes **no** hub events (CPQ precedent): confirmations go
through the response or the signed callback only.
"""

from __future__ import annotations

import base64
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

from nrm_simulator import apply, callback, deps, domain, url_guard
from nrm_simulator.config import auth_config
from nrm_simulator.seed import DEFAULT_CONFIG, SCENARIO_DEFAULTS, seeded_accounts
from nrm_simulator.store import NrmSimulatorStore

__all__ = ["handler", "reset_api_key_cache"]

#: The API key secret (Secrets Manager; the registry entry's auth).
API_KEY_SECRET_NAME = "galaxy/dev/nrm-simulator/api-key"

#: The API-key cache TTL (seconds) — the secret is read at run time and
#: cached per warm environment (rotation is picked up within the TTL).
_API_KEY_CACHE_TTL_S = 300.0

_api_key_cache: tuple[str, float] | None = None

#: The control API's closed config-update keys (contract ›
#: SimulatorConfigUpdate — additionalProperties false).
_CONFIG_MUTABLE_KEYS = frozenset(
    {
        "scenario",
        "seed",
        "latencyMs",
        "failureRate",
        "callbackDelayMs",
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


def _api_key_ok(request: TmfRequest) -> bool:
    """The data endpoints' auth: the ``X-Api-Key`` header must match the
    Secrets-Manager value — **constant-time comparison** (TM-IS-05)."""
    supplied = request.headers.get("x-api-key", "")
    expected = _api_key()
    # TM-IS-05: hmac.compare_digest — never ``==`` (timing side channel).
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


def _vendor_error(code: str, reason: str) -> dict[str, Any]:
    return {"error": {"code": code, "reason": reason}}


def _vendor_400(
    fn: Callable[[TmfRequest], TmfResponse],
) -> Callable[[TmfRequest], TmfResponse]:
    """Map a data core's ``TmfApiError`` (paging / filter validation) to the
    vendor 400 shape: the data surface answers **every** 400 as
    ``{error: {code, reason}}`` (TEST-NRM-2, m-0808). The control cores keep
    the TMF shape unchanged."""

    def wrapped(request: TmfRequest) -> TmfResponse:
        try:
            return fn(request)
        except TmfApiError as exc:
            return TmfResponse(
                400, _vendor_error("INVALID_REQUEST", exc.message or "Invalid request")
            )

    return wrapped


def _data_body_is_object(event: dict[str, Any]) -> bool:
    """True when the event body is absent/empty or a valid JSON object.

    Mirrors ``parse_request``'s body logic (base64-decode when
    ``isBase64Encoded``, ``json.loads``, require a dict) so the data surface
    can answer a malformed body with the vendor 400 shape **before** the
    shared ``tmf_handler`` raises its generic TMF 400 (TEST-NRM-2, m-0808)."""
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


#: The collection-filter enums (contract › ChargeStatus / ChargeRecordKind /
#: ChargeRecordStatus).
_CHARGE_STATUSES = frozenset({"pending", "active", "stopped"})
_RECORD_KINDS = frozenset({"charge-start", "charge-stop"})
#: The contract's ``ChargeRecordStatus`` enum includes ``rejected`` (the
#: charge's status at record time) — TEST-NRM-4. ``_CHARGE_STATUSES`` above
#: matches ``ChargeStatus``, which has no ``rejected``.
_RECORD_STATUSES = frozenset({"pending", "active", "stopped", "rejected"})


def _query_filter(request: TmfRequest, name: str) -> str | None:
    """A string collection filter (contract ``minLength: 1``): absent →
    ``None``; present-but-empty (``?name=``) → 400. A schema-violating filter
    is rejected, not silently bound as a parameter that matches nothing and
    returns a misleading 200 empty page (TEST-NRM-1)."""
    value = request.query.get(name)
    if value is None:
        return None
    if not value:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"'{name}' must be a non-empty string",
        )
    return value


def _enum_filter(request: TmfRequest, name: str, allowed: frozenset[str]) -> str | None:
    """An enum collection filter (contract ``enum``): absent → ``None``;
    present but outside the enum → 400 (TEST-NRM-1)."""
    value = request.query.get(name)
    if value is None:
        return None
    if value not in allowed:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Unknown '{name}' filter value",
        )
    return value


# ---------------------------------------------------------------------------
# Config resource + seeding
# ---------------------------------------------------------------------------


def _load_config(store: NrmSimulatorStore) -> dict[str, Any]:
    """The current config, seeding first when the store is unseeded."""
    config = store.get_config()
    if config is None:
        store.put_config_if_absent(dict(DEFAULT_CONFIG))
        _seed_accounts(store)
        config = store.get_config()
    if config is None:  # pragma: no cover — put_config_if_absent always creates
        raise TmfApiError(TmfErrorKind.DOWNSTREAM_UNAVAILABLE)
    return config


def _seed_accounts(store: NrmSimulatorStore) -> None:
    for account in seeded_accounts():
        if store.get_account(str(account["id"])) is None:
            store.put_account(account)


def _config_resource(config: dict[str, Any]) -> dict[str, Any]:
    """Project the stored config onto the contract's ``SimulatorConfig`` —
    the API key value is **never** returned."""
    return {
        "scenario": config.get("scenario"),
        "seed": config.get("seed"),
        "latencyMs": config.get("latencyMs"),
        "failureRate": config.get("failureRate"),
        "callbackDelayMs": config.get("callbackDelayMs"),
        "callbackUrl": config.get("callbackUrl"),
        "chargeCounter": int(config.get("chargeCounter", 0)),
    }


# ---------------------------------------------------------------------------
# Vendor data API handlers (the hub's call target)
# ---------------------------------------------------------------------------


def _list_accounts_core(request: TmfRequest) -> TmfResponse:
    if not _api_key_ok(request):
        return TmfResponse(
            401, _vendor_error("UNAUTHORIZED", "A valid X-Api-Key is required")
        )
    offset, limit = _paging(request)
    store = deps.get_store()
    accounts = store.list_accounts()
    page = accounts[offset : offset + limit]
    return TmfResponse(
        200,
        {"billingAccounts": page},
        headers={"X-Total-Count": str(len(accounts)), "X-Result-Count": str(len(page))},
    )


def _get_account_core(request: TmfRequest) -> TmfResponse:
    if not _api_key_ok(request):
        return TmfResponse(
            401, _vendor_error("UNAUTHORIZED", "A valid X-Api-Key is required")
        )
    account_id = request.path.rsplit("/", 1)[-1]
    store = deps.get_store()
    account = store.get_account(account_id)
    if account is None:
        return TmfResponse(
            404,
            _vendor_error("NOT_FOUND", f"Billing account {account_id} does not exist"),
        )
    return TmfResponse(200, account)


def _start_charge_core(request: TmfRequest) -> TmfResponse:
    if not _api_key_ok(request):
        return TmfResponse(
            401, _vendor_error("UNAUTHORIZED", "A valid X-Api-Key is required")
        )
    idempotency_key = request.headers.get("idempotency-key", "")
    if not idempotency_key:
        return TmfResponse(
            400, _vendor_error("INVALID_REQUEST", "Idempotency-Key is required")
        )
    body = request.json if isinstance(request.json, dict) else {}
    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else ""
    outcome = apply.start_charge(
        body,
        idempotency_key=idempotency_key,
        correlation_id=correlation_id,
        callback_sender=_callback_sender,
    )
    return TmfResponse(outcome.status, outcome.body)


def _stop_charge_core(request: TmfRequest) -> TmfResponse:
    if not _api_key_ok(request):
        return TmfResponse(
            401, _vendor_error("UNAUTHORIZED", "A valid X-Api-Key is required")
        )
    idempotency_key = request.headers.get("idempotency-key", "")
    if not idempotency_key:
        return TmfResponse(
            400, _vendor_error("INVALID_REQUEST", "Idempotency-Key is required")
        )
    body = request.json if isinstance(request.json, dict) else {}
    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else ""
    outcome = apply.stop_charge(
        body, idempotency_key=idempotency_key, correlation_id=correlation_id
    )
    return TmfResponse(outcome.status, outcome.body)


def _list_charges_core(request: TmfRequest) -> TmfResponse:
    if not _api_key_ok(request):
        return TmfResponse(
            401, _vendor_error("UNAUTHORIZED", "A valid X-Api-Key is required")
        )
    offset, limit = _paging(request)
    # TEST-NRM-1: the filters are contract minLength-1 / enum — a
    # schema-violating value is a 400, not a silent 200 empty page.
    order_item_ref = _query_filter(request, "orderItemRef")
    billing_account_id = _query_filter(request, "billingAccountId")
    status = _enum_filter(request, "status", _CHARGE_STATUSES)
    store = deps.get_store()
    charges, total = store.list_charges(
        order_item_ref=order_item_ref,
        billing_account_id=billing_account_id,
        status=status,
        offset=offset,
        limit=limit,
    )
    return TmfResponse(
        200,
        {"charges": charges},
        headers={"X-Total-Count": str(total), "X-Result-Count": str(len(charges))},
    )


def _get_charge_core(request: TmfRequest) -> TmfResponse:
    if not _api_key_ok(request):
        return TmfResponse(
            401, _vendor_error("UNAUTHORIZED", "A valid X-Api-Key is required")
        )
    charge_id = request.path.rsplit("/", 1)[-1]
    store = deps.get_store()
    charge = store.get_charge(charge_id)
    if charge is None:
        return TmfResponse(
            404, _vendor_error("NOT_FOUND", f"Charge {charge_id} does not exist")
        )
    return TmfResponse(200, charge)


def _callback_sender(payload: dict[str, Any], delay_s: float) -> None:
    """The apply path's callback seam: read the configured callbackUrl and
    send the signed confirmation (the url_guard re-runs at send — TM-IS-03)."""
    store = deps.get_store()
    config = _load_config(store)
    callback_url = config.get("callbackUrl")
    if not callback_url:
        return
    callback.send_signed_callback(callback_url=str(callback_url), payload=payload)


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
    current = _load_config(store)  # seed on first access
    updates: dict[str, Any] = {}
    scenario_changed = False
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
        scenario_changed = scenario != current.get("scenario")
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
            or not (0.0 <= float(value) <= 100.0)
        ):
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="failureRate must be between 0 and 100",
            )
        rate = float(value)
        # TEST-NRM-5: DynamoDB numbers carry exponents -128..126; a schema-
        # valid but denormal-tiny rate (e.g. 1.68e-283) underflows the
        # serializer and would 500. A rate below 1e-100 percent is
        # indistinguishable from 0 for the seeded RNG, so clamp it to 0.0 —
        # a valid input answers 2xx, never an uncaught 500.
        if 0.0 < rate < 1e-100:
            rate = 0.0
        updates["failureRate"] = rate
    if "callbackUrl" in body:
        url = body["callbackUrl"]
        if url is not None:
            # TM-IS-03: the url_guard at config-write — fail closed (the
            # previous config stays in effect on a 400).
            url_guard.validate_callback_url(str(url))
        updates["callbackUrl"] = url
    # A scenario switch applies the scenario's effective latency / callback-
    # delay defaults unless the same request set them explicitly (design §9.2
    # — `slow` injects latency beyond the hub's read timeout;
    # `late-confirmation` delays the confirmation beyond the platform's
    # confirmation deadline).
    if scenario_changed:
        new_scenario = str(updates["scenario"])
        scenario_defaults = SCENARIO_DEFAULTS.get(new_scenario, {})
        for field, default in scenario_defaults.items():
            if field not in updates:
                updates[field] = default
    if updates:
        store.put_config(updates)
    return TmfResponse(200, _config_resource(_load_config(store)))


def _list_scenarios_core(request: TmfRequest) -> TmfResponse:
    _require_admin()
    catalogue = domain.scenario_catalogue()
    resources = [
        {"name": info.name, "description": info.description} for info in catalogue
    ]
    return TmfResponse(200, {"scenarios": resources})


def _seed_core(request: TmfRequest) -> TmfResponse:
    _require_admin()
    store = deps.get_store()
    _load_config(store)  # seeds config + accounts
    accounts = store.list_accounts()
    return TmfResponse(200, {"seeded": True, "billingAccounts": len(accounts)})


def _reset_core(request: TmfRequest) -> TmfResponse:
    _require_admin()
    store = deps.get_store()
    # deploy-3 (board m-1063): RESET clears the **run state** but preserves
    # the callback wiring — ``callbackUrl`` is environment configuration (the
    # hub receiver's URL), not run state. Wiping it silently downgraded every
    # post-reset confirmation to the poll path (the 9.3 suite resets before
    # each module). Only an explicit ``PUT {"callbackUrl": null}`` clears it.
    current = store.get_config()
    preserved_callback_url = (current or {}).get("callbackUrl")
    cleared = store.delete_all()
    store.restore_config(dict(DEFAULT_CONFIG))
    if preserved_callback_url is not None:
        store.put_config({"callbackUrl": preserved_callback_url})
    _seed_accounts(store)
    return TmfResponse(200, {"reset": True, "clearedRecords": cleared})


_RECORD_RESOURCE_FIELDS = frozenset(
    {
        "id",
        "kind",
        "status",
        "orderItemRef",
        "billingAccountRef",
        "idempotencyKey",
        "createdAt",
        "updatedAt",
    }
)


def _record_resource(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": record["id"],
        "kind": record.get("kind"),
        "status": record.get("status"),
        "orderItemRef": record.get("orderItemRef"),
        "billingAccountRef": record.get("billingAccountRef"),
        "idempotencyKey": record.get("idempotencyKey"),
        "createdAt": record.get("createdAt"),
        "updatedAt": record.get("updatedAt"),
    }


def _list_charge_records_core(request: TmfRequest) -> TmfResponse:
    _require_admin()
    offset, limit = _paging(request)
    # TEST-NRM-1: the filters are contract enum / minLength-1 — a
    # schema-violating value is a 400, not a silent 200 empty page.
    kind = _enum_filter(request, "kind", _RECORD_KINDS)
    status = _enum_filter(request, "status", _RECORD_STATUSES)
    order_item_ref = _query_filter(request, "orderItemRef")
    store = deps.get_store()
    records, total = store.list_records(
        kind=kind,
        status=status,
        order_item_ref=order_item_ref,
        offset=offset,
        limit=limit,
    )
    resources = [_record_resource(record) for record in records]
    return TmfResponse(
        200,
        {"chargeRecords": resources},
        headers={"X-Total-Count": str(total), "X-Result-Count": str(len(resources))},
    )


def _get_charge_record_core(request: TmfRequest) -> TmfResponse:
    _require_admin()
    record_id = request.path.rsplit("/", 1)[-1]
    store = deps.get_store()
    record = store.get_record(record_id)
    if record is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(200, _record_resource(record))


# ---------------------------------------------------------------------------
# Route dispatch
# ---------------------------------------------------------------------------

_Handler = Callable[[TmfRequest], TmfResponse]

#: The data endpoints (API-key auth; ``exempt=True`` on the factory — the
#: API-key check inside the core is their authentication, and the vendor-style
#: errors are returned as bodies, not raised as TmfApiError). The cores are
#: wrapped in :func:`_vendor_400` so paging/filter ``TmfApiError``s answer the
#: vendor 400 shape (TEST-NRM-2, m-0808).
_DATA_HANDLERS: dict[tuple[str, str], _Handler] = {
    ("GET", "/v1/billingAccounts"): _vendor_400(_list_accounts_core),
    ("GET", "/v1/billingAccounts/{id}"): _vendor_400(_get_account_core),
    ("POST", "/v1/charges"): _vendor_400(_start_charge_core),
    ("GET", "/v1/charges"): _vendor_400(_list_charges_core),
    ("GET", "/v1/charges/{id}"): _vendor_400(_get_charge_core),
    ("POST", "/v1/charge-stops"): _vendor_400(_stop_charge_core),
}

#: The control API endpoints (admin JWT; TMF-shaped errors).
_CONTROL_HANDLERS: dict[tuple[str, str], _Handler] = {
    ("GET", "/_sim/nrm/config"): _get_config_core,
    ("PUT", "/_sim/nrm/config"): _put_config_core,
    ("GET", "/_sim/nrm/scenarios"): _list_scenarios_core,
    ("POST", "/_sim/nrm/seed"): _seed_core,
    ("POST", "/_sim/nrm/reset"): _reset_core,
    ("GET", "/_sim/nrm/chargeRecords"): _list_charge_records_core,
    ("GET", "/_sim/nrm/chargeRecords/{id}"): _get_charge_record_core,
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
            handler, handler_name=f"nrm-sim.{route_key[0].lower()}", exempt=True
        )
    else:
        wrapped = tmf_handler(
            handler,
            handler_name=f"nrm-sim{route_key[1].replace('/', '.')}",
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

    if is_data and not _data_body_is_object(event):
        # TEST-NRM-2 (m-0808): the data surface answers a malformed body with
        # the vendor 400 shape, before the shared parse_request TMF 400.
        correlation_id = resolve_correlation_id(headers) or new_correlation_id()
        return _proxy_response(
            400,
            _vendor_error("INVALID_REQUEST", "a JSON object body is required"),
            correlation_id,
        )

    wrapped = _wrapped_handler(route_key, route_handler, is_data=is_data)
    return wrapped(event, context)
