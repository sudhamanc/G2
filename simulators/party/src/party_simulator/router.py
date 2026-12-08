"""The party simulator Lambda entry point — dispatch, data + control APIs
(design §8 — tasks 7.2/7.3).

The stack wires every contract route of ``galaxy-dev-party-simulator`` to **one**
Lambda whose handler is ``party_simulator.router.handler``. Two surfaces
(design D8):

- the **vendor-style data API** (``/customers``, ``/partyRoles``,
  ``/billingAccounts``) — **unauthenticated** (``exempt=True``; it stands in for
  a real source-of-truth API reachable over the public internet), vendor-style
  errors, lookup by id and external id, mutation (create, update including
  rename), state retention. The selected **scenario** (read from the ``CONFIG``
  item per call) deterministically controls the responses: ``happy`` serves the
  live records, ``stale-data`` serves the seed snapshots, ``down`` rejects every
  data call with a vendor-style error;
- the **control API** (``/_sim/party/*``) — handler-side Cognito JWT + the
  delivered ``admin`` role (the CPQ-simulator D7 pattern; missing claim → fail
  closed), TMF-shaped errors.

The scenario is run state in the ``CONFIG`` item; ``PUT /_sim/party/config``
updates it and subsequent data calls read the new scenario — no redeployment
(the spec's live-switch scenario).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

from galaxy_common.auth import Caller, current_caller
from galaxy_common.handler import TmfRequest, TmfResponse, tmf_handler
from galaxy_common.idempotency import IdempotencySpec
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from party_simulator import config, deps, domain, seed
from party_simulator.store import PartySimulatorStore

__all__ = ["handler"]

#: ``(event, context) -> proxy-response`` — the shape of every tmf_handler.
_Handler = Callable[[dict[str, Any], Any], dict[str, Any]]

#: The control-API base path (contract › servers / paths).
_CONTROL_BASE = "/_sim/party"

#: The data-API resource families and their store kinds.
_DATA_KINDS = ("customers", "partyRoles", "billingAccounts")

#: The create/update key sets and required fields per kind.
_CREATE_KEYS = {
    "customers": domain.CUSTOMER_CREATE_KEYS,
    "partyRoles": domain.PARTY_ROLE_CREATE_KEYS,
    "billingAccounts": domain.BILLING_ACCOUNT_CREATE_KEYS,
}
_UPDATE_KEYS = {
    "customers": domain.CUSTOMER_UPDATE_KEYS,
    "partyRoles": domain.PARTY_ROLE_UPDATE_KEYS,
    "billingAccounts": domain.BILLING_ACCOUNT_UPDATE_KEYS,
}
_REQUIRED_ON_CREATE = {
    "customers": ("externalId", "name"),
    "partyRoles": ("externalId", "name", "customerExternalId"),
    "billingAccounts": ("externalId", "name", "customerExternalId"),
}


class VendorError(Exception):
    """A vendor-style data-API error (``{"error", "message"}``)."""

    def __init__(self, status: int, error: str, message: str) -> None:
        self.status = status
        self.error = error
        self.message = message
        super().__init__(message)


def _vendor_response(exc: VendorError) -> dict[str, Any]:
    return {
        "statusCode": exc.status,
        "body": json.dumps({"error": exc.error, "message": exc.message}),
        "headers": {"content-type": "application/json"},
    }


def _now_iso() -> str:
    import time

    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ---------------------------------------------------------------------------
# Control-API auth gate (D7 / CPQ-simulator pattern: handler-side admin check)
# ---------------------------------------------------------------------------


def _require_admin() -> Caller:
    """The verified caller must hold the ``admin`` role (fail closed).

    The roles come from the **verified** ``cognito:groups`` claim (set by
    ``galaxy_common.auth.authenticate``); a missing claim yields ``roles=()``
    and a 403. M2M clients get ``roles=()`` — and a different audience — so
    they are rejected at 401/403.
    """
    caller = current_caller()
    if caller is None or "admin" not in caller.roles:
        raise TmfApiError(
            TmfErrorKind.AUTHORIZATION,
            reason="Forbidden",
            message="The admin role is required for this operation",
        )
    return caller


def _body(request: TmfRequest) -> dict[str, Any]:
    body = request.json
    if body is None:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")
    return body


# ---------------------------------------------------------------------------
# Scenario / injection (design §8)
# ---------------------------------------------------------------------------


def _load_config(store: PartySimulatorStore) -> dict[str, Any]:
    """The current run config (seeded defaults when absent)."""
    item = store.get_config()
    if item is None:
        return dict(seed.DEFAULT_CONFIG)
    return {
        field: item[field]
        for field in ("scenario", "latencyMs", "failureRate", "seed")
        if field in item
    }


def _apply_scenario(store: PartySimulatorStore) -> str:
    """Read the scenario from the ``CONFIG`` item per call and apply the
    injected latency / failure rate. ``down`` rejects every data call; the
    scenario is read fresh per call, so a mid-run switch takes effect without
    redeployment."""
    cfg = _load_config(store)
    scenario = str(cfg.get("scenario", "happy"))
    if scenario == "down":
        raise VendorError(
            503, "service_unavailable", "The source of truth is unavailable"
        )
    latency = cfg.get("latencyMs")
    if isinstance(latency, int) and latency > 0:
        deps.get_sleep()(latency / 1000.0)
    failure = cfg.get("failureRate")
    if (
        isinstance(failure, (int, float))
        and not isinstance(failure, bool)
        and deps.get_random().random() * 100 < failure
    ):
        raise VendorError(
            503, "service_unavailable", "The source of truth is unavailable"
        )
    return scenario


def _served_records(
    store: PartySimulatorStore, kind: str, scenario: str
) -> list[dict[str, Any]]:
    """The records the data API serves under the scenario: ``stale-data``
    serves the **seed snapshots** (never mutated); ``happy`` serves the live
    records."""
    if scenario == "stale-data":
        return store.get_seed_snapshot(kind)
    return store.list_records(kind)


def _strip_storage_keys(record: dict[str, Any]) -> dict[str, Any]:
    """Project a stored record onto the vendor-style shape (no storage keys)."""
    return {
        key: value
        for key, value in record.items()
        if key not in ("pk", "sk", "entity", "created_at")
    }


# ---------------------------------------------------------------------------
# Data API handlers (unauthenticated — vendor-style)
# ---------------------------------------------------------------------------


def _parse_paging_int(raw: str | None, name: str, default: int) -> int:
    """One paging query value as a **non-negative** integer (SEC-PA-01).

    A non-integer or negative value is a vendor-style 400
    (``invalid_request``) — never an unhandled ``ValueError`` (a TMF 500 on
    the unauthenticated data API) and never negative slicing (a negative
    offset counts from the end, a negative limit truncates the page)."""
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise VendorError(
            400, "invalid_request", f"'{name}' must be a non-negative integer"
        ) from None
    if value < 0:
        raise VendorError(
            400, "invalid_request", f"'{name}' must be a non-negative integer"
        )
    return value


def _list_data(kind: str) -> Callable[[TmfRequest], TmfResponse]:
    def list_handler(request: TmfRequest) -> TmfResponse:
        store = deps.get_store()
        scenario = _apply_scenario(store)
        records = _served_records(store, kind, scenario)
        external_id = request.query.get("externalId")
        if external_id is not None:
            records = [r for r in records if r.get("externalId") == external_id]
        # offset/limit applied in code (demo-scale volumes), validated
        # vendor-style (SEC-PA-01).
        offset = _parse_paging_int(request.query.get("offset"), "offset", 0)
        limit = _parse_paging_int(request.query.get("limit"), "limit", len(records))
        page = [_strip_storage_keys(r) for r in records[offset : offset + limit]]
        return TmfResponse(200, page)

    return list_handler


def _create_data(kind: str) -> Callable[[TmfRequest], TmfResponse]:
    def create_handler(request: TmfRequest) -> TmfResponse:
        store = deps.get_store()
        _apply_scenario(store)  # down rejects every data call
        payload = _body(request)
        domain.reject_unknown_keys(payload, _CREATE_KEYS[kind])
        for field in _REQUIRED_ON_CREATE[kind]:
            value = payload.get(field)
            if not isinstance(value, str) or not value.strip():
                raise VendorError(400, "invalid_request", f"{field} is required")
        external_id = payload["externalId"]
        # Duplicate external identifier on create → 409 conflict.
        for existing in store.list_records(kind):
            if existing.get("externalId") == external_id:
                raise VendorError(
                    409,
                    "conflict",
                    "A record with this externalId already exists",
                )
        record_id = f"sim-{uuid.uuid4().hex[:12]}"
        record = {"id": record_id, **{k: v for k, v in payload.items()}}
        store.put_record(kind, record)
        return TmfResponse(201, record)

    return create_handler


def _get_data(kind: str) -> Callable[[TmfRequest], TmfResponse]:
    def get_handler(request: TmfRequest) -> TmfResponse:
        store = deps.get_store()
        scenario = _apply_scenario(store)
        record_id = _path_id(request, kind)
        if scenario == "stale-data":
            for record in store.get_seed_snapshot(kind):
                if record.get("id") == record_id:
                    return TmfResponse(200, _strip_storage_keys(record))
            raise VendorError(404, "not_found", "No record with the given id")
        record = store.get_record(kind, record_id)
        if record is None:
            raise VendorError(404, "not_found", "No record with the given id")
        return TmfResponse(200, _strip_storage_keys(record))

    return get_handler


def _update_data(kind: str) -> Callable[[TmfRequest], TmfResponse]:
    def update_handler(request: TmfRequest) -> TmfResponse:
        store = deps.get_store()
        _apply_scenario(store)  # down rejects every data call
        record_id = _path_id(request, kind)
        payload = _body(request)
        domain.reject_unknown_keys(payload, _UPDATE_KEYS[kind])
        existing = store.get_record(kind, record_id)
        if existing is None:
            raise VendorError(404, "not_found", "No record with the given id")
        # id and externalId are NOT mutable (a rename leaves them unchanged).
        updated = {**existing, **payload, "id": record_id}
        store.put_record(kind, updated)
        return TmfResponse(200, _strip_storage_keys(updated))

    return update_handler


def _path_id(request: TmfRequest, kind: str) -> str:
    """The ``{id}`` path segment for the data resource (the last segment)."""
    segments = [segment for segment in request.path.split("/") if segment]
    if not segments:
        raise VendorError(404, "not_found", "No record with the given id")
    return segments[-1]


# ---------------------------------------------------------------------------
# Control API handlers (admin-protected — TMF-shaped)
# ---------------------------------------------------------------------------


def _config_resource(item: dict[str, Any]) -> dict[str, Any]:
    return {
        field: item[field]
        for field in ("scenario", "latencyMs", "failureRate", "seed", "updatedAt")
        if field in item
    }


def _get_config(request: TmfRequest) -> TmfResponse:
    _require_admin()
    store = deps.get_store()
    item = store.get_config()
    if item is None:
        # Ensure seeded, then read.
        seed.seed_all(store)
        item = store.get_config() or {}
    return TmfResponse(200, _config_resource(item))


def _put_config(request: TmfRequest) -> TmfResponse:
    _require_admin()
    store = deps.get_store()
    payload = _body(request)
    domain.reject_unknown_keys(payload, domain.CONFIG_MUTABLE_KEYS)
    # All-or-nothing: every value validated BEFORE the write — an invalid
    # config leaves the previous one in effect (spec scenario).
    updates: dict[str, Any] = {}
    for field, value in payload.items():
        updates[field] = domain.validate_config_value(field, value)
    store.put_config(updates)
    return TmfResponse(200, _config_resource(store.get_config() or {}))


def _list_scenarios(request: TmfRequest) -> TmfResponse:
    _require_admin()
    return TmfResponse(
        200,
        [
            {"name": name, "description": domain.SCENARIO_DESCRIPTIONS[name]}
            for name in domain.SCENARIOS
        ],
    )


def _seed_control(request: TmfRequest) -> TmfResponse:
    _require_admin()
    store = deps.get_store()
    seeded = seed.seed_all(store, force=False)
    return TmfResponse(
        200,
        {
            "seededAt": _now_iso(),
            "customersSeeded": seeded.get("customers", 0),
            "partyRolesSeeded": seeded.get("partyRoles", 0),
            "billingAccountsSeeded": seeded.get("billingAccounts", 0),
            "configCreated": False,  # get-or-create: never reports a new config
        },
    )


def _reset_control(request: TmfRequest) -> TmfResponse:
    _require_admin()
    store = deps.get_store()
    cleared = store.delete_all_records()
    # Re-create the seed snapshots + live records + default config.
    store.put_seed_snapshot_if_absent("customers", seed.SEED_RECORDS["customers"])
    store.put_seed_snapshot_if_absent("partyRoles", seed.SEED_RECORDS["partyRoles"])
    store.put_seed_snapshot_if_absent(
        "billingAccounts", seed.SEED_RECORDS["billingAccounts"]
    )
    seeded = seed.seed_all(store, force=True)
    return TmfResponse(
        200,
        {
            "resetAt": _now_iso(),
            "recordsCleared": cleared,
            "customersSeeded": seeded.get("customers", 0),
            "partyRolesSeeded": seeded.get("partyRoles", 0),
            "billingAccountsSeeded": seeded.get("billingAccounts", 0),
            "configRestored": True,
        },
    )


# ---------------------------------------------------------------------------
# tmf_handler wiring
# ---------------------------------------------------------------------------


def _data_business(
    fn: Callable[[TmfRequest], TmfResponse],
) -> Callable[[TmfRequest], TmfResponse]:
    """Wrap a data-API business function so a :class:`VendorError` becomes a
    vendor-shaped ``TmfResponse`` (the ``tmf_handler`` factory would otherwise
    contain it as a TMF 500 — the data API is vendor-style, not TMF)."""

    def business(request: TmfRequest) -> TmfResponse:
        try:
            return fn(request)
        except VendorError as exc:
            return TmfResponse(exc.status, {"error": exc.error, "message": exc.message})

    return business


#: The data API is unauthenticated (design D8 — it stands in for a real
#: source-of-truth API reachable over the public internet; flagged for the
#: security reviewer). Each handler is ``exempt=True`` (a deliberate, reviewed
#: public endpoint).
customer_list_handler = tmf_handler(
    _data_business(_list_data("customers")),
    exempt=True,
    handler_name="sim-customer-list",
)
customer_create_handler = tmf_handler(
    _data_business(_create_data("customers")),
    exempt=True,
    handler_name="sim-customer-create",
)
customer_get_handler = tmf_handler(
    _data_business(_get_data("customers")), exempt=True, handler_name="sim-customer-get"
)
customer_update_handler = tmf_handler(
    _data_business(_update_data("customers")),
    exempt=True,
    handler_name="sim-customer-update",
)

party_role_list_handler = tmf_handler(
    _data_business(_list_data("partyRoles")),
    exempt=True,
    handler_name="sim-partyRole-list",
)
party_role_create_handler = tmf_handler(
    _data_business(_create_data("partyRoles")),
    exempt=True,
    handler_name="sim-partyRole-create",
)
party_role_get_handler = tmf_handler(
    _data_business(_get_data("partyRoles")),
    exempt=True,
    handler_name="sim-partyRole-get",
)
party_role_update_handler = tmf_handler(
    _data_business(_update_data("partyRoles")),
    exempt=True,
    handler_name="sim-partyRole-update",
)

billing_account_list_handler = tmf_handler(
    _data_business(_list_data("billingAccounts")),
    exempt=True,
    handler_name="sim-billingAccount-list",
)
billing_account_create_handler = tmf_handler(
    _data_business(_create_data("billingAccounts")),
    exempt=True,
    handler_name="sim-billingAccount-create",
)
billing_account_get_handler = tmf_handler(
    _data_business(_get_data("billingAccounts")),
    exempt=True,
    handler_name="sim-billingAccount-get",
)
billing_account_update_handler = tmf_handler(
    _data_business(_update_data("billingAccounts")),
    exempt=True,
    handler_name="sim-billingAccount-update",
)

get_config_handler = tmf_handler(
    _get_config, auth=config.auth_config(), handler_name="sim-get-config"
)
put_config_handler = tmf_handler(
    _put_config,
    auth=config.auth_config(),
    idempotency=IdempotencySpec(required=False),
    handler_name="sim-put-config",
)
list_scenarios_handler = tmf_handler(
    _list_scenarios, auth=config.auth_config(), handler_name="sim-list-scenarios"
)
seed_handler = tmf_handler(
    _seed_control,
    auth=config.auth_config(),
    idempotency=IdempotencySpec(required=False),
    handler_name="sim-seed",
)
reset_handler = tmf_handler(
    _reset_control,
    auth=config.auth_config(),
    idempotency=IdempotencySpec(required=False),
    handler_name="sim-reset",
)


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


def _match(path: str, method: str) -> _Handler | None:
    """The per-route handler for ``(path, method)``, or None when no route."""
    segments = [segment for segment in path.split("/") if segment]

    # Control API: /_sim/party/{config,scenarios,seed,reset}
    if segments[:2] == ["_sim", "party"]:
        rest = segments[2:]
        if rest == ["config"]:
            if method == "GET":
                return get_config_handler
            if method == "PUT":
                return put_config_handler
        if rest == ["scenarios"] and method == "GET":
            return list_scenarios_handler
        if rest == ["seed"] and method == "POST":
            return seed_handler
        if rest == ["reset"] and method == "POST":
            return reset_handler
        return None

    # Data API: /{kind} or /{kind}/{id}
    if not segments:
        return None
    kind, *tail = segments
    if kind not in _DATA_KINDS:
        return None
    if not tail:
        if method == "GET":
            return _DATA_LIST[kind]
        if method == "POST":
            return _DATA_CREATE[kind]
        return None
    if len(tail) == 1:
        if method == "GET":
            return _DATA_GET[kind]
        if method == "PUT":
            return _DATA_UPDATE[kind]
    return None


_DATA_LIST = {
    "customers": customer_list_handler,
    "partyRoles": party_role_list_handler,
    "billingAccounts": billing_account_list_handler,
}
_DATA_CREATE = {
    "customers": customer_create_handler,
    "partyRoles": party_role_create_handler,
    "billingAccounts": billing_account_create_handler,
}
_DATA_GET = {
    "customers": customer_get_handler,
    "partyRoles": party_role_get_handler,
    "billingAccounts": billing_account_get_handler,
}
_DATA_UPDATE = {
    "customers": customer_update_handler,
    "partyRoles": party_role_update_handler,
    "billingAccounts": billing_account_update_handler,
}


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Lambda entry point: dispatch the request to its per-route handler."""
    if not isinstance(event, dict):
        return _vendor_response(VendorError(400, "invalid_request", "Malformed event"))
    request_context = event.get("requestContext")
    http = request_context.get("http") if isinstance(request_context, dict) else None
    path = str(http.get("path", "")) if isinstance(http, dict) else ""
    method = str(http.get("method", "")).upper() if isinstance(http, dict) else ""

    route = _match(path, method)
    if route is None:
        return _vendor_response(VendorError(404, "not_found", "No such route"))
    try:
        return route(event, context)
    except VendorError as exc:
        return _vendor_response(exc)
