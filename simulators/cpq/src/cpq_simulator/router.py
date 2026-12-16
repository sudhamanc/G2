"""The CPQ simulator Lambda entry point — dispatch, auth gate and handlers.

The stack wires every contract route of ``galaxy-dev-cpq-simulator`` (base
path ``/_sim/cpq``) to **one** Lambda whose handler is
``cpq_simulator.router.handler``. Dispatch matches the first path segment that
names a resource family, then the method and the remaining segments:

| Route                       | Handler            | Idempotency            |
|-----------------------------|--------------------|------------------------|
| ``GET /config``             | ``get_config``     | n/a (read)             |
| ``PUT /config``             | ``put_config``     | optional               |
| ``PUT /scenario``           | ``select_scenario``| optional               |
| ``GET /scenarios``          | ``list_scenarios`` | n/a (read)             |
| ``GET /templates``          | ``list_templates`` | n/a (read)             |
| ``GET /templates/{id}``     | ``get_template``   | n/a (read)             |
| ``POST /submissions``       | ``create_submission`` | **required**        |
| ``GET /submissions``        | ``list_submissions``| n/a (read)            |
| ``GET /submissions/{id}``   | ``get_submission`` | n/a (read)             |
| ``POST /reset``             | ``reset``          | optional               |
| ``POST /seed``              | ``seed``           | optional               |
| anything else               | TMF-shaped 404     | —                      |

Authentication is required-by-default in every per-route ``tmf_handler`` (a
known route always authenticates before any work); only an unmatched route is
answered here (404 — it addresses no protected data). The **admin gate** is a
handler-side ``"admin" in caller.roles`` check on the **verified**
``cognito:groups`` claim (delivered ``demo.py`` precedent, fail closed:
missing claim → ``roles=()`` → 403; no Cedar call — TM-CPQ-04 recorded
deviation). The correlation id is validated by the handler factory
(``^[A-Za-z0-9._-]{1,64}$`` else generated and echoed).
"""

from __future__ import annotations

import base64
import hmac
import json
import time
import uuid
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any

from galaxy_common.auth import Caller, current_caller
from galaxy_common.handler import TmfRequest, TmfResponse, tmf_handler
from galaxy_common.idempotency import IdempotencySpec
from galaxy_common.observability import (
    get_correlation,
    new_correlation_id,
    resolve_correlation_id,
)
from galaxy_common.tmf import TmfApiError, TmfErrorKind, tmf_error_response

from cpq_simulator import agreements, config, deps, seed
from cpq_simulator.domain import (
    SCENARIO_SCRIPTS,
    Identity,
    RetryPolicy,
    ScenarioScript,
    attempt_outcome,
    backoff_before_ms,
    build_cancel_product_order,
    build_product_order,
    check_injection_budget,
    is_retryable_status,
    resolve_identity,
    resolve_injection,
    validate_channel,
    validate_identity_value,
    validate_scenario_name,
)
from cpq_simulator.m2m import TokenUnavailableError
from cpq_simulator.store import CpqSimulatorStore
from cpq_simulator.target_client import TargetCallError, send_async
from cpq_simulator.url_guard import validate_target_url

__all__ = ["handler"]

#: The path id of the current request (``/templates/{id}``,
#: ``/submissions/{id}``), set by the router before dispatch and read by the
#: per-route handler (TmfRequest is frozen, so the id cannot ride on it).
_current_path_id: ContextVar[str | None] = ContextVar("cpq_path_id", default=None)

#: Raw body limit for every route (control payloads are small).
MAX_BODY_BYTES = 64 * 1024

#: The closed ``SubmissionCreate`` payload keys (contract, T-7).
_SUBMISSION_CREATE_KEYS = frozenset(
    {"templateId", "channel", "externalId", "idempotencyKey", "relatedOrderId"}
)

#: The closed ``SimulatorConfigUpdate`` payload keys (contract, T-7). The
#: server-managed ``submissionCounter`` and the identity fields are rejected
#: with a 400 naming the key.
_CONFIG_MUTABLE_KEYS = frozenset(
    {
        "scenario",
        "seed",
        "latencyMs",
        "failureRate",
        "readTimeoutMs",
        "retryPolicy",
        "targetUrl",
        "channel",
        "agreementReads",
    }
)

#: The agreement read surface's failure-injection modes (contract ›
#: AgreementReadConfig.mode).
_AGREEMENT_READ_MODES = frozenset({"ok", "fail", "timeout"})

#: The agreement ``status`` enum (contract › Agreement.status — Galaxy's
#: convention enum; the platform requires ``active`` for an agreement-path
#: order).
_AGREEMENT_STATUSES = frozenset(
    {"draft", "active", "suspended", "terminated", "expired"}
)

#: The hang duration for ``agreementReads.mode: timeout`` — it must exceed the
#: hub's read timeout for the agreement system (the registry entry's ``readMs``
#: is 15000), so the hub classifies the read a retryable ``target-timeout`` and
#: the platform fails intake cleanly (503). The value is never logged.
_AGREEMENT_TIMEOUT_HANG_S = 20.0

#: The closed ``ScenarioSelection`` payload keys.
_SCENARIO_SELECTION_KEYS = frozenset({"scenario"})

#: Submission statuses (contract filter enum).
_STATUSES = frozenset({"pending", "completed", "rejected", "failed"})
_CHANNELS = frozenset({"sync", "async"})


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ---------------------------------------------------------------------------
# Auth gate (D7 / TM-CPQ-04: handler-side admin check, no Cedar call)
# ---------------------------------------------------------------------------


def _require_admin() -> Caller:
    """The verified caller must hold the ``admin`` role (fail closed).

    The roles come from the **verified** ``cognito:groups`` claim (set by
    ``galaxy_common.auth.authenticate``); a missing claim yields ``roles=()``
    and a 403. M2M clients get ``roles=()`` — and a different audience — so
    they are rejected at 401/403 (T-2).
    """
    caller = current_caller()
    if caller is None or "admin" not in caller.roles:
        raise TmfApiError(
            TmfErrorKind.AUTHORIZATION,
            reason="Forbidden",
            message="The admin role is required for this operation",
        )
    return caller


# ---------------------------------------------------------------------------
# Agreement read surface auth (D15 / threat-model build-verification point 5)
# ---------------------------------------------------------------------------

#: The API-key cache TTL (seconds) — the secret is read at run time and cached
#: per warm environment (rotation is picked up within the TTL; the NRM
#: precedent).
_API_KEY_CACHE_TTL_S = 300.0

_api_key_cache: tuple[str, float] | None = None


def reset_api_key_cache() -> None:
    """Drop the cached agreement API key (test teardown)."""
    global _api_key_cache
    _api_key_cache = None


def _api_key() -> str:
    """The agreement read surface's API key, read from Secrets Manager at run
    time (cached per warm environment; the value is never logged)."""
    global _api_key_cache
    cached = _api_key_cache
    if cached is not None and cached[1] > time.monotonic():
        return cached[0]
    response = deps.get_secrets().get_secret_value(
        SecretId=config.api_key_secret_name()
    )
    value = str(response["SecretString"])
    _api_key_cache = (value, time.monotonic() + _API_KEY_CACHE_TTL_S)
    return value


def _require_api_key(request: TmfRequest) -> None:
    """The agreement read surface's auth: the ``X-Api-Key`` header must match
    the Secrets-Manager value — **constant-time comparison** (TM-IS-05).

    This is the ``agreementApiKey`` scheme (contract › securitySchemes). It is
    **independent** of the control API's admin JWT (D15 / build-verification
    point 5): the dispatch routes each base path to its own handler family, so
    a request to the agreement surface never falls through to the admin-JWT
    path (and vice versa). A missing or invalid key is a TMF-shaped 401.
    """
    supplied = request.headers.get("x-api-key", "")
    expected = _api_key()
    if not supplied or not hmac.compare_digest(expected, supplied):
        raise TmfApiError(
            TmfErrorKind.AUTHENTICATION,
            reason="Unauthorized",
            message="A valid X-Api-Key is required for the agreement read surface",
        )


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


def _reject_unknown_keys(payload: dict[str, Any], allowed: frozenset[str]) -> None:
    """T-7: a key outside a closed payload's allowlist → 400 naming the key."""
    for key in payload:
        if key not in allowed:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"{key} is not a configurable field",
            )


def _paging(request: TmfRequest) -> tuple[int, int]:
    """``offset``/``limit`` validation (TMF630 paging; contract bounds)."""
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


# -- fields= selection (allow-lists incl. nested members) ----------------------

_PRODUCT_ORDER_PROPS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "externalId",
        "state",
        "requestedStartDate",
        "requestedCompletionDate",
        "creationDate",
        "description",
        "category",
        "priority",
        "productOrderItem",
        "place",
        "relatedParty",
        "billingAccount",
        "orderRelationship",
    }
)
_ERROR_PROPS = frozenset(
    {"code", "reason", "message", "status", "referenceError", "@type"}
)
_ASYNC_ACCEPTANCE_PROPS = frozenset({"channel", "accepted", "messageId", "acceptedAt"})
_CANCEL_PROPS = frozenset(
    {
        "id",
        "href",
        "@type",
        "productOrder",
        "cancellationReason",
        "requestedCancellationDate",
        "creationDate",
        "state",
    }
)
_ATTEMPT_LOG_PROPS = frozenset(
    {
        "attempt",
        "outcome",
        "responseStatus",
        "plannedLatencyMs",
        "injected",
        "startedAt",
    }
)

#: The required properties per resource (contract ``Submission.required`` /
#: ``OrderTemplate.required`` — the TMF630 identity fields ``id``/``href``/
#: ``@type`` plus ``name`` for templates). A ``fields=`` selection always
#: keeps them, so a projection can never produce a schema-violating body
#: (TEST-CPQ-1; the platform convention — product-catalog ``specifications.py``).
TEMPLATE_REQUIRED_FIELDS: tuple[str, ...] = ("id", "href", "@type", "name")
SUBMISSION_REQUIRED_FIELDS: tuple[str, ...] = ("id", "href", "@type")

#: The ``fields=`` allow-lists (contract: every attribute incl. nested members;
#: an unknown attribute is rejected with a TMF 400). ``None`` = whole value.
TEMPLATE_FIELDS_ALLOWLIST: dict[str, frozenset[str] | None] = {
    "id": None,
    "href": None,
    "@type": None,
    "@baseType": None,
    "@schemaLocation": None,
    "name": None,
    "description": None,
    "productOrder": _PRODUCT_ORDER_PROPS,
    "adoptionBatch": None,
    "createdAt": None,
}
SUBMISSION_FIELDS_ALLOWLIST: dict[str, frozenset[str] | None] = {
    "id": None,
    "href": None,
    "@type": None,
    "@baseType": None,
    "@schemaLocation": None,
    "externalId": None,
    "idempotencyKey": None,
    "templateId": None,
    "scenario": None,
    "channel": None,
    "status": None,
    "request": _PRODUCT_ORDER_PROPS | _CANCEL_PROPS,
    "responseStatus": None,
    "responseBody": _PRODUCT_ORDER_PROPS
    | _CANCEL_PROPS
    | _ERROR_PROPS
    | _ASYNC_ACCEPTANCE_PROPS,
    "orderId": None,
    "attempts": None,
    "attemptLog": _ATTEMPT_LOG_PROPS,
    "createdAt": None,
    "updatedAt": None,
}


def _select_fields(
    item: dict[str, Any],
    fields: list[str],
    allowlist: dict[str, frozenset[str] | None],
    required: tuple[str, ...],
) -> dict[str, Any]:
    """Apply ``fields=`` selection; an unknown attribute → TMF 400.

    The schema's ``required`` fields are always kept (TEST-CPQ-1): a
    projection can never produce a body that violates the declared schema.
    """
    if not fields:
        return item
    selected: dict[str, Any] = {}
    nested_requests: dict[str, set[str]] = {}
    for field in fields:
        if "." in field:
            top, _, sub = field.partition(".")
            allowed_sub = allowlist.get(top)
            if top not in allowlist or allowed_sub is None or sub not in allowed_sub:
                raise TmfApiError(
                    TmfErrorKind.VALIDATION,
                    reason="InvalidInput",
                    message=f"{field} is not a selectable attribute",
                )
            nested_requests.setdefault(top, set()).add(sub)
            continue
        if field not in allowlist:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"{field} is not a selectable attribute",
            )
        if field in item:
            selected[field] = item[field]
    for top, requested in nested_requests.items():
        value = item.get(top)
        if isinstance(value, dict):
            selected[top] = {k: v for k, v in value.items() if k in requested}
        elif isinstance(value, list):
            selected[top] = [
                {k: v for k, v in entry.items() if k in requested}
                if isinstance(entry, dict)
                else entry
                for entry in value
            ]
    # The required identity fields ride along regardless of the selection.
    for field in required:
        if field in item and field not in selected:
            selected[field] = item[field]
    return selected


# ---------------------------------------------------------------------------
# Config and scenario handlers (task 4.2)
# ---------------------------------------------------------------------------


def _load_config(store: CpqSimulatorStore) -> dict[str, Any]:
    """The current config, seeding first when the store is unseeded."""
    config_item = store.get_config()
    if config_item is None:
        seed.seed_all(store)
        config_item = store.get_config()
    if config_item is None:  # pragma: no cover — seed_all always creates it
        raise TmfApiError(TmfErrorKind.DOWNSTREAM_UNAVAILABLE)
    return config_item


def _load_scenario(store: CpqSimulatorStore, name: str) -> ScenarioScript:
    item = store.get_scenario(name)
    if item is not None:
        return ScenarioScript.from_item(item)
    if name in SCENARIO_SCRIPTS:
        return SCENARIO_SCRIPTS[name]
    raise TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="InvalidInput",
        message=f"unknown scenario {name}",
    )


#: The contract ``SimulatorConfig`` fields (GET/PUT /config body). The
#: internal storage keys (``pk``/``sk``/``entity``) and the TTL never leave
#: the store (RC-2 — TMF630 resources carry ``id``/``href``/``@type``, not
#: storage keys).
_CONFIG_FIELDS = (
    "scenario",
    "seed",
    "latencyMs",
    "failureRate",
    "readTimeoutMs",
    "retryPolicy",
    "targetUrl",
    "channel",
    "agreementReads",
    "submissionCounter",
    "updatedAt",
)


def _config_resource(item: dict[str, Any]) -> dict[str, Any]:
    """Project the stored config onto the contract's ``SimulatorConfig``.

    Only fields present in the item are carried: a nullable field set to
    ``null`` is stored as absent (DynamoDB has no null type — ``_clean``
    strips it), so the body never leaks storage keys and the fail-safe
    ``targetUrl`` default stays omitted.
    """
    return {field: item[field] for field in _CONFIG_FIELDS if field in item}


def _get_config(request: TmfRequest) -> TmfResponse:
    _require_admin()
    return TmfResponse(
        status=200, body=_config_resource(_load_config(deps.get_store()))
    )


def _validate_agreement_reads(value: Any) -> dict[str, Any]:
    """Validate an ``agreementReads`` config payload (contract ›
    AgreementReadConfig — closed, ``mode`` required). An invalid value is
    rejected with a TMF 400 and the previous configuration stays in effect."""
    if not isinstance(value, dict):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="agreementReads must be an object",
        )
    _reject_unknown_keys(value, frozenset({"mode", "latencyMs"}))
    mode = value.get("mode")
    if mode not in _AGREEMENT_READ_MODES:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="agreementReads.mode must be one of: fail, ok, timeout",
        )
    latency = value.get("latencyMs")
    if latency is not None and (
        not isinstance(latency, int)
        or isinstance(latency, bool)
        or not (0 <= latency <= 60000)
    ):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="agreementReads.latencyMs must be between 0 and 60000 or null",
        )
    result: dict[str, Any] = {"mode": mode}
    if latency is not None:
        result["latencyMs"] = latency
    return result


def _apply_agreement_read_injection(store: CpqSimulatorStore) -> None:
    """The ``agreementReads`` failure injection (contract › AgreementReadConfig;
    task 6.1) applied to every agreement read:

    - ``mode: ok`` — serve the read (``latencyMs`` injects a per-read latency);
    - ``mode: fail`` — every read returns a TMF 503;
    - ``mode: timeout`` — every read hangs past the hub's read timeout (the hub
      then classifies it a retryable ``target-timeout`` and the platform fails
      intake cleanly with a 503).

    This is how the platform's clean-failure path (intake 503, retry creates one
    order) is demonstrated — changed without redeployment through ``PUT
    /config``.
    """
    reads = _load_config(store).get("agreementReads") or {}
    mode = str(reads.get("mode", "ok"))
    sleep = deps.get_sleep()
    if mode == "ok":
        latency = reads.get("latencyMs")
        if latency:
            sleep(int(latency) / 1000.0)
        return
    if mode == "fail":
        raise TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="ServiceUnavailable",
            message="the agreement system is configured to fail agreement reads",
        )
    # mode == "timeout": hang past the hub's read timeout, then fail.
    sleep(_AGREEMENT_TIMEOUT_HANG_S)
    raise TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="ServiceUnavailable",
        message="the agreement system read timed out",
    )


def _put_config(request: TmfRequest) -> TmfResponse:
    _require_admin()
    store = deps.get_store()
    payload = _body(request)
    _reject_unknown_keys(payload, _CONFIG_MUTABLE_KEYS)
    current = _load_config(store)

    updates: dict[str, Any] = {}
    if "scenario" in payload:
        updates["scenario"] = validate_scenario_name(payload["scenario"])
    if "seed" in payload:
        seed_value = payload["seed"]
        if not isinstance(seed_value, str) or not (1 <= len(seed_value) <= 64):
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="seed must be a string of 1 to 64 characters",
            )
        updates["seed"] = seed_value
    if "latencyMs" in payload:
        latency = payload["latencyMs"]
        if latency is not None and (
            not isinstance(latency, int)
            or isinstance(latency, bool)
            or not (0 <= latency <= 60000)
        ):
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="latencyMs must be between 0 and 60000 or null",
            )
        updates["latencyMs"] = latency
    if "failureRate" in payload:
        rate = payload["failureRate"]
        if rate is not None and (
            not isinstance(rate, (int, float))
            or isinstance(rate, bool)
            or not (0 <= rate <= 100)
        ):
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="failureRate must be between 0 and 100 or null",
            )
        updates["failureRate"] = rate
    if "readTimeoutMs" in payload:
        timeout = payload["readTimeoutMs"]
        if (
            not isinstance(timeout, int)
            or isinstance(timeout, bool)
            or not (1000 <= timeout <= 30000)
        ):
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="readTimeoutMs must be between 1000 and 30000",
            )
        updates["readTimeoutMs"] = timeout
    if "retryPolicy" in payload:
        policy_payload = payload["retryPolicy"]
        if not isinstance(policy_payload, dict):
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="retryPolicy must be an object",
            )
        updates["retryPolicy"] = RetryPolicy.from_dict(policy_payload).to_dict()
    if "targetUrl" in payload:
        target = payload["targetUrl"]
        if target is not None:
            if not isinstance(target, str):
                raise TmfApiError(
                    TmfErrorKind.VALIDATION,
                    reason="InvalidInput",
                    message="targetUrl must be a URL or null",
                )
            # The SSRF guard (design §8) — invalid → 400, previous kept.
            validate_target_url(target)
        updates["targetUrl"] = target
    if "channel" in payload:
        updates["channel"] = validate_channel(payload["channel"])
    if "agreementReads" in payload:
        updates["agreementReads"] = _validate_agreement_reads(payload["agreementReads"])

    # The bounded-injection budget (design §5): the worst-case total of the
    # MERGED config must fit 270 s.
    merged = {**current, **updates}
    scenario = _load_scenario(store, str(merged.get("scenario", "happy")))
    effective_latency, _ = resolve_injection(
        merged.get("latencyMs"), merged.get("failureRate"), scenario
    )
    check_injection_budget(
        RetryPolicy.from_dict(merged.get("retryPolicy") or {}),
        effective_latency,
        int(merged.get("readTimeoutMs", 10000)),
    )

    # All-or-nothing: every value validated before the write — an invalid
    # config leaves the previous one in effect (spec scenario).
    store.put_config(updates)
    return TmfResponse(status=200, body=_config_resource(store.get_config() or {}))


def _select_scenario(request: TmfRequest) -> TmfResponse:
    _require_admin()
    store = deps.get_store()
    payload = _body(request)
    _reject_unknown_keys(payload, _SCENARIO_SELECTION_KEYS)
    name = validate_scenario_name(payload.get("scenario"))
    _load_config(store)  # ensure seeded
    store.put_config({"scenario": name})
    return TmfResponse(status=200, body=_config_resource(store.get_config() or {}))


def _list_scenarios(request: TmfRequest) -> TmfResponse:
    _require_admin()
    store = deps.get_store()
    _load_config(store)  # ensure seeded
    items = store.list_scenarios()
    descriptors = [ScenarioScript.from_item(item).to_item() for item in items]
    return TmfResponse(status=200, body=descriptors)


# ---------------------------------------------------------------------------
# Template handlers (task 4.2)
# ---------------------------------------------------------------------------


def _template_resource(item: dict[str, Any]) -> dict[str, Any]:
    template_id = str(item["id"])
    resource = {
        "id": template_id,
        "href": f"{config.API_BASE_PATH}/templates/{template_id}",
        "@type": "OrderTemplate",
        "name": item.get("name"),
        "description": item.get("description"),
        "productOrder": item.get("productOrder"),
        # The migration-adoption demo payload (add-installed-base-read-and-
        # adopt task 6.4): the template record carries no ``productOrder`` —
        # the demo reads this template and POSTs its ``adoptionBatch`` to
        # inventory-sync's ``/adoptionBatch``.
        "adoptionBatch": item.get("adoptionBatch"),
        "createdAt": item.get("createdAt"),
    }
    return resource


def _list_templates(request: TmfRequest) -> TmfResponse:
    _require_admin()
    store = deps.get_store()
    _load_config(store)
    offset, limit = _paging(request)
    fields = _fields(request)
    items = [_template_resource(item) for item in store.list_templates()]
    page = items[offset : offset + limit]
    return TmfResponse(
        status=200,
        body=[
            _select_fields(
                item, fields, TEMPLATE_FIELDS_ALLOWLIST, TEMPLATE_REQUIRED_FIELDS
            )
            for item in page
        ],
        headers={
            "x-total-count": str(len(items)),
            "x-result-count": str(len(page)),
        },
    )


def _get_template(request: TmfRequest, template_id: str) -> TmfResponse:
    _require_admin()
    store = deps.get_store()
    _load_config(store)
    item = store.get_template(template_id)
    if item is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(
        status=200,
        body=_select_fields(
            _template_resource(item),
            _fields(request),
            TEMPLATE_FIELDS_ALLOWLIST,
            TEMPLATE_REQUIRED_FIELDS,
        ),
    )


# ---------------------------------------------------------------------------
# TMF651 Agreement read surface (task 6.1) — the simulator standing in for the
# external agreement system. Authenticated with the agreementApiKey scheme
# (X-Api-Key), INDEPENDENT of the control API's admin JWT (D15 / build-
# verification point 5): the dispatch routes each base path to its own handler
# family, so neither surface falls through to the other.
# ---------------------------------------------------------------------------


def _list_agreement(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/agreementManagement/v5/agreement`` — a paginated TMF651
    collection (TMF630 conventions: ``offset``/``limit`` with ``X-Total-Count``
    and ``X-Result-Count``, ``fields=`` selection)."""
    _require_api_key(request)
    store = deps.get_store()
    _apply_agreement_read_injection(store)
    offset, limit = _paging(request)
    fields = _fields(request)
    items = [agreements.agreement_resource(item) for item in store.list_agreements()]
    page = items[offset : offset + limit]
    return TmfResponse(
        status=200,
        body=[
            _select_fields(
                item,
                fields,
                agreements.AGREEMENT_FIELDS_ALLOWLIST,
                agreements.AGREEMENT_REQUIRED_FIELDS,
            )
            for item in page
        ],
        headers={
            "x-total-count": str(len(items)),
            "x-result-count": str(len(page)),
        },
    )


def _get_agreement(request: TmfRequest, agreement_id: str) -> TmfResponse:
    """``GET /tmf-api/agreementManagement/v5/agreement/{id}`` — one agreement
    (the read the platform performs at order intake). An unknown id is a TMF
    404."""
    _require_api_key(request)
    store = deps.get_store()
    _apply_agreement_read_injection(store)
    item = store.get_agreement(agreement_id)
    if item is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND,
            reason="NotFound",
            message=f"no agreement '{agreement_id}'",
        )
    return TmfResponse(
        status=200,
        body=_select_fields(
            agreements.agreement_resource(item),
            _fields(request),
            agreements.AGREEMENT_FIELDS_ALLOWLIST,
            agreements.AGREEMENT_REQUIRED_FIELDS,
        ),
    )


# ---------------------------------------------------------------------------
# Agreement seeding + state control (task 6.2) — admin-JWT protected control
# endpoints under /_sim/cpq. These change the agreement store the read surface
# serves; agreements are seedable and state-changeable without redeployment.
# ---------------------------------------------------------------------------


def _validate_agreement_payload(payload: dict[str, Any]) -> None:
    """Boundary-validate a ``seedAgreement`` payload (contract › Agreement):
    the required identity fields (``id``, ``@type``, ``name``, ``status``) and
    the ``status`` enum. The payload is the full TMF651 Agreement document."""
    agreement_id = payload.get("id")
    if not isinstance(agreement_id, str) or not agreement_id:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="id is required and must be a non-empty string",
        )
    resource_type = payload.get("@type")
    if resource_type != "Agreement":
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="@type must be 'Agreement'",
        )
    name = payload.get("name")
    if not isinstance(name, str) or not name:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="name is required and must be a non-empty string",
        )
    status = payload.get("status")
    if status not in _AGREEMENT_STATUSES:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="status must be one of: draft, active, suspended, terminated, expired",
        )


def _seed_agreement(request: TmfRequest) -> TmfResponse:
    """``POST /_sim/cpq/agreements`` (seedAgreement) — seed one agreement into
    the read surface's store. An id that already exists is a TMF 409 (use the
    state-control endpoint to change an existing agreement's state)."""
    _require_admin()
    store = deps.get_store()
    _load_config(store)  # ensure the seeded state (demo agreements) exists
    payload = _body(request)
    _validate_agreement_payload(payload)
    agreement_id = str(payload["id"])
    if store.get_agreement(agreement_id) is not None:
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=f"agreement '{agreement_id}' already exists",
        )
    item = {
        **store.agreement_key(agreement_id),
        **payload,
        "created_at": int(time.time() * 1000),
    }
    store.put_agreement(item)
    resource = agreements.agreement_resource(item)
    return TmfResponse(
        status=201,
        body=resource,
        headers={"location": f"{config.AGREEMENT_BASE_PATH}/agreement/{agreement_id}"},
    )


def _set_agreement_state(request: TmfRequest, agreement_id: str) -> TmfResponse:
    """``PUT /_sim/cpq/agreements/{id}/state`` (setAgreementState) — change an
    agreement's ``status`` without redeployment. An unknown id is a TMF 404; an
    invalid state a TMF 400."""
    _require_admin()
    store = deps.get_store()
    _load_config(store)  # ensure the seeded state (demo agreements) exists
    payload = _body(request)
    _reject_unknown_keys(payload, frozenset({"status"}))
    status = payload.get("status")
    if status not in _AGREEMENT_STATUSES:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="status must be one of: draft, active, suspended, terminated, expired",
        )
    if store.get_agreement(agreement_id) is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND,
            reason="NotFound",
            message=f"no agreement '{agreement_id}'",
        )
    store.update_agreement_status(agreement_id, str(status))
    item = store.get_agreement(agreement_id)
    assert item is not None  # just read it; the state write cannot delete it
    return TmfResponse(status=200, body=agreements.agreement_resource(item))


# ---------------------------------------------------------------------------
# Submission execution (task 4.4, design §5.1–§5.3)
# ---------------------------------------------------------------------------


def _create_submission(request: TmfRequest) -> TmfResponse:
    _require_admin()
    store = deps.get_store()
    payload = _body(request) if request.json is not None else {}
    _reject_unknown_keys(payload, _SUBMISSION_CREATE_KEYS)

    # TM-CPQ-03: boundary-bound the trigger-supplied identity values before
    # anything else touches them.
    for field in ("externalId", "idempotencyKey", "relatedOrderId"):
        if payload.get(field) is not None:
            validate_identity_value(payload[field], field)

    config_item = _load_config(store)
    scenario_name = str(config_item.get("scenario", "happy"))
    scenario = _load_scenario(store, scenario_name)

    related_order_id = payload.get("relatedOrderId")
    if scenario.requires_related_order_id and not related_order_id:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"relatedOrderId is required for the {scenario_name} scenario",
        )

    # Template resolution (cancellation is built from relatedOrderId in code).
    template_id = str(payload.get("templateId") or scenario.template_id or "")
    template: dict[str, Any] | None = None
    if scenario.kind != "cancellation":
        if not template_id:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="no order template is configured for this scenario",
            )
        template = store.get_template(template_id)
        if template is None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"unknown templateId {template_id}",
            )
        template_id = str(template["id"])

    # Channel resolution: the trigger overrides the configured mode.
    channel_mode = str(
        payload.get("channel") or (config_item.get("channel") or {}).get("mode", "sync")
    )
    if channel_mode not in _CHANNELS:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="channel must be sync or async",
        )
    target_url = config_item.get("targetUrl")
    if channel_mode == "sync" and not target_url:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="TargetNotConfigured",
            message="No order-intake target is configured; set targetUrl before submitting",
        )
    channel_config = config_item.get("channel") or {}
    if channel_mode == "async" and not channel_config.get("target"):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="the async channel is not configured; set channel.kind and channel.target",
        )

    # Atomic counter, then identity (design §3.1) and the order build (§3.4).
    counter = store.increment_submission_counter()
    prior = None
    if scenario.identity == "repeat-last":
        latest = store.latest_submission()
        if latest is not None and latest.get("externalId"):
            prior = Identity(
                external_id=str(latest["externalId"]),
                idempotency_key=str(latest.get("idempotencyKey", "")),
            )
    identity = resolve_identity(
        scenario=scenario,
        counter=counter,
        template_id=template_id or "cancellation",
        external_id=payload.get("externalId"),
        idempotency_key=payload.get("idempotencyKey"),
        prior=prior,
    )

    creation_date = _now_iso()
    if scenario.kind == "cancellation":
        order = build_cancel_product_order(str(related_order_id))
    else:
        assert template is not None
        order = build_product_order(
            template["productOrder"],
            external_id=identity.external_id,
            related_order_id=related_order_id,
        )

    # The record is written BEFORE the first attempt (history survives a
    # timeout, design D3).
    submission_id = str(uuid.uuid4())
    record: dict[str, Any] = {
        "id": submission_id,
        "href": f"{config.API_BASE_PATH}/submissions/{submission_id}",
        "@type": "Submission",
        "externalId": identity.external_id,
        "idempotencyKey": identity.idempotency_key,
        "templateId": template_id or None,
        "scenario": scenario_name,
        "channel": channel_mode,
        "status": "pending",
        "request": order,
        "attempts": 0,
        "attemptLog": [],
        "createdAt": creation_date,
        "updatedAt": creation_date,
    }
    store.write_submission(record)

    latency_raw, failure_raw = resolve_injection(
        config_item.get("latencyMs"), config_item.get("failureRate"), scenario
    )
    # DynamoDB numbers come back as int/Decimal — coerce for the seeded RNG.
    latency = int(latency_raw)
    failure_rate = float(failure_raw)
    policy = RetryPolicy.from_dict(config_item.get("retryPolicy") or {})
    sleep = deps.get_sleep()

    # The correlation id tmf_handler resolved for THIS request: it validates
    # the inbound X-Correlation-Id (TM-02) or generates one, and activates it
    # as the request's correlation context before dispatch. Reading the raw
    # header instead defaulted to "" when the header was absent — and SQS
    # rejects a message attribute with an empty String value
    # (InvalidParameterValue), which failed the async channel. Use the active
    # context so the channel carries the SAME id the request logs carry (a
    # fresh new_correlation_id() here would not match the request's id).
    _correlation = get_correlation()
    correlation_id = (
        _correlation.correlation_id
        if _correlation is not None
        else new_correlation_id()
    )

    if channel_mode == "async":
        outcome = _run_async(
            store=store,
            submission_id=submission_id,
            config_item=config_item,
            scenario_name=scenario_name,
            counter=counter,
            order=order,
            identity=identity,
            correlation_id=correlation_id,
            latency=latency,
            failure_rate=failure_rate,
            sleep=sleep,
        )
    else:
        outcome = _run_sync(
            store=store,
            submission_id=submission_id,
            config_item=config_item,
            scenario=scenario,
            scenario_name=scenario_name,
            counter=counter,
            order=order,
            identity=identity,
            correlation_id=correlation_id,
            latency=latency,
            failure_rate=failure_rate,
            policy=policy,
            sleep=sleep,
        )

    # Finalise the record and return 201 with it regardless of the target's
    # verdict (the record's status carries the outcome, HLD flow 3B).
    store.update_submission(
        submission_id,
        {
            "status": outcome["status"],
            "responseStatus": outcome.get("responseStatus"),
            "responseBody": outcome.get("responseBody"),
            "orderId": outcome.get("orderId"),
            "attempts": outcome["attempts"],
            "attemptLog": outcome["attemptLog"],
            "updatedAt": _now_iso(),
        },
    )
    final = store.get_submission(submission_id) or {**record, **outcome}
    # The 201 representation is the same projection as GET /submissions/{id}
    # (RC-2 — no storage keys leak into the body).
    body = _submission_resource(final)
    return TmfResponse(
        status=201,
        body=body,
        headers={"location": body["href"]},
    )


def _run_sync(
    *,
    store: CpqSimulatorStore,
    submission_id: str,
    config_item: dict[str, Any],
    scenario: ScenarioScript,
    scenario_name: str,
    counter: int,
    order: dict[str, Any],
    identity: Identity,
    correlation_id: str,
    latency: int,
    failure_rate: float,
    policy: RetryPolicy,
    sleep: Callable[[float], None],
) -> dict[str, Any]:
    """The sync attempt loop (design §5.1–§5.2).

    The seeded RNG decides **injected** failures (synthetic 503/timeout, no
    real HTTP call, ``injected: true``) and injected latency (sleep the planned
    value, then the real call). Retryable failures sleep the backoff and retry
    with the **same** ``externalId`` + ``Idempotency-Key``; non-retryable 4xx
    stops immediately (``rejected``); exhaustion → ``failed``.
    """
    client = deps.get_target_client()
    base_url = str(config_item["targetUrl"])
    timeout_s = int(config_item.get("readTimeoutMs", 10000)) / 1000.0
    attempt_log: list[dict[str, Any]] = []
    status = "failed"
    response_status: int | None = None
    response_body: Any = None
    order_id: str | None = None

    for attempt in range(1, policy.max_attempts + 1):
        started_at = _now_iso()
        outcome = attempt_outcome(
            str(config_item.get("seed", "")),
            scenario_name,
            counter,
            attempt,
            failure_rate,
            latency,
        )
        if outcome.planned_latency_ms > 0:
            sleep(outcome.planned_latency_ms / 1000.0)

        if outcome.fails:
            # Injected failure: a synthetic downstream error without a real
            # HTTP call (design §5.2) — deterministic under the seed.
            attempt_log.append(
                {
                    "attempt": attempt,
                    "outcome": "failed",
                    "responseStatus": 503,
                    "plannedLatencyMs": outcome.planned_latency_ms,
                    "injected": True,
                    "startedAt": started_at,
                }
            )
            _record_progress(store, submission_id, attempt_log)
            if attempt < policy.max_attempts:
                sleep(backoff_before_ms(policy, attempt + 1) / 1000.0)
                continue
            status = "failed"
            response_status = 503
            break

        try:
            if scenario.kind == "cancellation":
                response = client.post_cancel_product_order(
                    base_url,
                    body=order,
                    external_id=identity.external_id,
                    idempotency_key=identity.idempotency_key,
                    correlation_id=correlation_id,
                    timeout_s=timeout_s,
                )
            else:
                response = client.post_product_order(
                    base_url,
                    body=order,
                    external_id=identity.external_id,
                    idempotency_key=identity.idempotency_key,
                    correlation_id=correlation_id,
                    timeout_s=timeout_s,
                )
        except TokenUnavailableError:
            # RC-3: a token-exchange / dependency outage is the design's
            # 503 ServiceUnavailable — not a retryable target failure and
            # not a 500. Finalise the record as failed (it was written
            # pending before the first attempt and must never be left
            # pending) and map to DOWNSTREAM_UNAVAILABLE. The message names
            # only the exception type (never the request, which carries the
            # client secret).
            attempt_log.append(
                {
                    "attempt": attempt,
                    "outcome": "failed",
                    "responseStatus": 503,
                    "plannedLatencyMs": outcome.planned_latency_ms,
                    "injected": False,
                    "startedAt": started_at,
                }
            )
            store.update_submission(
                submission_id,
                {
                    "status": "failed",
                    "responseStatus": 503,
                    "responseBody": {
                        "code": "503",
                        "reason": "ServiceUnavailable",
                        "message": "the M2M token exchange is unavailable",
                        "status": "503",
                    },
                    "attempts": len(attempt_log),
                    "attemptLog": attempt_log,
                    "updatedAt": _now_iso(),
                },
            )
            raise TmfApiError(
                TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
                message=(
                    "The M2M token exchange is unavailable; "
                    "the submission was recorded as failed"
                ),
            ) from None
        except TargetCallError:
            # A timeout / connection error — retryable (design §3.3).
            attempt_log.append(
                {
                    "attempt": attempt,
                    "outcome": "timeout",
                    "responseStatus": None,
                    "plannedLatencyMs": outcome.planned_latency_ms,
                    "injected": False,
                    "startedAt": started_at,
                }
            )
            _record_progress(store, submission_id, attempt_log)
            if attempt < policy.max_attempts:
                sleep(backoff_before_ms(policy, attempt + 1) / 1000.0)
                continue
            status = "failed"
            break

        if 200 <= response.status < 300:
            attempt_log.append(
                {
                    "attempt": attempt,
                    "outcome": "success",
                    "responseStatus": response.status,
                    "plannedLatencyMs": outcome.planned_latency_ms,
                    "injected": False,
                    "startedAt": started_at,
                }
            )
            status = "completed"
            response_status = response.status
            response_body = response.body
            order_id = (
                response.body.get("id") if isinstance(response.body, dict) else None
            )
            _record_progress(store, submission_id, attempt_log)
            break

        if is_retryable_status(response.status):
            attempt_log.append(
                {
                    "attempt": attempt,
                    "outcome": "failed",
                    "responseStatus": response.status,
                    "plannedLatencyMs": outcome.planned_latency_ms,
                    "injected": False,
                    "startedAt": started_at,
                }
            )
            _record_progress(store, submission_id, attempt_log)
            if attempt < policy.max_attempts:
                sleep(backoff_before_ms(policy, attempt + 1) / 1000.0)
                continue
            status = "failed"
            response_status = response.status
            response_body = response.body
            break

        # Non-retryable 4xx: recorded as rejected with the target's TMF error
        # body; the retry policy is NOT applied (HLD flow 3B).
        attempt_log.append(
            {
                "attempt": attempt,
                "outcome": "rejected",
                "responseStatus": response.status,
                "plannedLatencyMs": outcome.planned_latency_ms,
                "injected": False,
                "startedAt": started_at,
            }
        )
        status = "rejected"
        response_status = response.status
        response_body = response.body
        _record_progress(store, submission_id, attempt_log)
        break

    return {
        "status": status,
        "responseStatus": response_status,
        "responseBody": response_body,
        "orderId": order_id,
        "attempts": len(attempt_log),
        "attemptLog": attempt_log,
    }


def _run_async(
    *,
    store: CpqSimulatorStore,
    submission_id: str,
    config_item: dict[str, Any],
    scenario_name: str,
    counter: int,
    order: dict[str, Any],
    identity: Identity,
    correlation_id: str,
    latency: int,
    failure_rate: float,
    sleep: Callable[[float], None],
) -> dict[str, Any]:
    """The async channel send (design §5.3): one delivery, acceptance recorded.

    The same ``ProductOrder`` body, ``externalId`` and ``Idempotency-Key`` go
    over the configured channel (SQS or EventBridge); the record marks the
    channel and the acceptance. **No outbox/event write anywhere** (D10).
    """
    attempt_log: list[dict[str, Any]] = []
    started_at = _now_iso()
    outcome = attempt_outcome(
        str(config_item.get("seed", "")),
        scenario_name,
        counter,
        1,
        failure_rate,
        latency,
    )
    if outcome.planned_latency_ms > 0:
        sleep(outcome.planned_latency_ms / 1000.0)
    if outcome.fails:
        attempt_log.append(
            {
                "attempt": 1,
                "outcome": "failed",
                "responseStatus": 503,
                "plannedLatencyMs": outcome.planned_latency_ms,
                "injected": True,
                "startedAt": started_at,
            }
        )
        _record_progress(store, submission_id, attempt_log)
        return {
            "status": "failed",
            "responseStatus": 503,
            "responseBody": None,
            "orderId": None,
            "attempts": 1,
            "attemptLog": attempt_log,
        }
    try:
        acceptance = send_async(
            config_item.get("channel") or {},
            body=order,
            external_id=identity.external_id,
            idempotency_key=identity.idempotency_key,
            correlation_id=correlation_id,
        )
    except Exception as exc:  # noqa: BLE001 — the channel's failure is the
        # record's business, not the API's (contained; no secret detail).
        attempt_log.append(
            {
                "attempt": 1,
                "outcome": "failed",
                "responseStatus": None,
                "plannedLatencyMs": outcome.planned_latency_ms,
                "injected": False,
                "startedAt": started_at,
            }
        )
        _record_progress(store, submission_id, attempt_log)
        return {
            "status": "failed",
            "responseStatus": None,
            "responseBody": {
                "code": "503",
                "reason": "ServiceUnavailable",
                "message": f"async channel delivery failed: {type(exc).__name__}",
                "status": "503",
            },
            "orderId": None,
            "attempts": 1,
            "attemptLog": attempt_log,
        }
    attempt_log.append(
        {
            "attempt": 1,
            "outcome": "success",
            "responseStatus": 200,
            "plannedLatencyMs": outcome.planned_latency_ms,
            "injected": False,
            "startedAt": started_at,
        }
    )
    _record_progress(store, submission_id, attempt_log)
    return {
        "status": "completed",
        "responseStatus": 200,
        "responseBody": acceptance,
        "orderId": None,
        "attempts": 1,
        "attemptLog": attempt_log,
    }


def _record_progress(
    store: CpqSimulatorStore, submission_id: str, attempt_log: list[dict[str, Any]]
) -> None:
    """Update the record after each attempt (history survives a timeout)."""
    store.update_submission(
        submission_id,
        {
            "attempts": len(attempt_log),
            "attemptLog": attempt_log,
            "updatedAt": _now_iso(),
        },
    )


# ---------------------------------------------------------------------------
# Submission history handlers (task 4.5)
# ---------------------------------------------------------------------------


def _submission_filters(request: TmfRequest) -> dict[str, str]:
    filters: dict[str, str] = {}
    scenario = request.query.get("scenario")
    if scenario is not None:
        filters["scenario"] = validate_scenario_name(scenario)
    channel = request.query.get("channel")
    if channel is not None:
        if channel not in _CHANNELS:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="channel filter must be sync or async",
            )
        filters["channel"] = channel
    status = request.query.get("status")
    if status is not None:
        if status not in _STATUSES:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="status filter must be pending, completed, rejected or failed",
            )
        filters["status"] = status
    external_id = request.query.get("externalId")
    if external_id is not None:
        filters["externalId"] = validate_identity_value(external_id, "externalId")
    return filters


def _submission_resource(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "href": item.get(
            "href", f"{config.API_BASE_PATH}/submissions/{item.get('id')}"
        ),
        "@type": "Submission",
        "externalId": item.get("externalId"),
        "idempotencyKey": item.get("idempotencyKey"),
        "templateId": item.get("templateId"),
        "scenario": item.get("scenario"),
        "channel": item.get("channel"),
        "status": item.get("status"),
        "request": item.get("request"),
        "responseStatus": item.get("responseStatus"),
        "responseBody": item.get("responseBody"),
        "orderId": item.get("orderId"),
        "attempts": item.get("attempts"),
        "attemptLog": item.get("attemptLog"),
        "createdAt": item.get("createdAt"),
        "updatedAt": item.get("updatedAt"),
    }


def _list_submissions(request: TmfRequest) -> TmfResponse:
    _require_admin()
    store = deps.get_store()
    offset, limit = _paging(request)
    fields = _fields(request)
    filters = _submission_filters(request)
    items, total = store.list_submissions(offset=offset, limit=limit, filters=filters)
    page = [_submission_resource(item) for item in items]
    return TmfResponse(
        status=200,
        body=[
            _select_fields(
                item, fields, SUBMISSION_FIELDS_ALLOWLIST, SUBMISSION_REQUIRED_FIELDS
            )
            for item in page
        ],
        headers={
            "x-total-count": str(total),
            "x-result-count": str(len(page)),
        },
    )


def _get_submission(request: TmfRequest, submission_id: str) -> TmfResponse:
    _require_admin()
    store = deps.get_store()
    item = store.get_submission(submission_id)
    if item is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(
        status=200,
        body=_select_fields(
            _submission_resource(item),
            _fields(request),
            SUBMISSION_FIELDS_ALLOWLIST,
            SUBMISSION_REQUIRED_FIELDS,
        ),
    )


def _reset(request: TmfRequest) -> TmfResponse:
    _require_admin()
    store = deps.get_store()
    cleared = store.delete_all_submissions()
    summary = seed.seed_all(store, restore_config=True)
    return TmfResponse(
        status=200,
        body={
            "resetAt": _now_iso(),
            "submissionsCleared": cleared,
            "templatesSeeded": summary.templates_seeded,
            "agreementsSeeded": summary.agreements_seeded,
            "configRestored": True,
        },
    )


def _seed(request: TmfRequest) -> TmfResponse:
    _require_admin()
    store = deps.get_store()
    summary = seed.seed_all(store, restore_config=False)
    return TmfResponse(
        status=200,
        body={
            "seededAt": _now_iso(),
            "templatesSeeded": summary.templates_seeded,
            "agreementsSeeded": summary.agreements_seeded,
            "configCreated": summary.config_created,
        },
    )


# ---------------------------------------------------------------------------
# Per-route handlers (tmf_handler: required-by-default auth + idempotency)
# ---------------------------------------------------------------------------

_AUTH = config.auth_config()

get_config_handler = tmf_handler(_get_config, auth=_AUTH, handler_name="cpq-get-config")
put_config_handler = tmf_handler(
    _put_config,
    auth=_AUTH,
    idempotency=IdempotencySpec(required=False),
    handler_name="cpq-put-config",
)
select_scenario_handler = tmf_handler(
    _select_scenario,
    auth=_AUTH,
    idempotency=IdempotencySpec(required=False),
    handler_name="cpq-select-scenario",
)
list_scenarios_handler = tmf_handler(
    _list_scenarios, auth=_AUTH, handler_name="cpq-list-scenarios"
)
list_templates_handler = tmf_handler(
    _list_templates, auth=_AUTH, handler_name="cpq-list-templates"
)
create_submission_handler = tmf_handler(
    _create_submission,
    auth=_AUTH,
    idempotency=IdempotencySpec(required=True),
    handler_name="cpq-create-submission",
)
list_submissions_handler = tmf_handler(
    _list_submissions, auth=_AUTH, handler_name="cpq-list-submissions"
)
reset_handler = tmf_handler(
    _reset,
    auth=_AUTH,
    idempotency=IdempotencySpec(required=False),
    handler_name="cpq-reset",
)
seed_handler = tmf_handler(
    _seed,
    auth=_AUTH,
    idempotency=IdempotencySpec(required=False),
    handler_name="cpq-seed",
)


def _get_template_handler(request: TmfRequest) -> TmfResponse:
    # The template id travels in the path segment; the router stages it in the
    # ``_current_path_id`` contextvar before dispatch (TmfRequest is frozen).
    template_id = _current_path_id.get()
    if not template_id:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return _get_template(request, template_id)


def _get_submission_handler(request: TmfRequest) -> TmfResponse:
    submission_id = _current_path_id.get()
    if not submission_id:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return _get_submission(request, submission_id)


def _get_agreement_handler(request: TmfRequest) -> TmfResponse:
    agreement_id = _current_path_id.get()
    if not agreement_id:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return _get_agreement(request, agreement_id)


def _set_agreement_state_handler(request: TmfRequest) -> TmfResponse:
    agreement_id = _current_path_id.get()
    if not agreement_id:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return _set_agreement_state(request, agreement_id)


get_template_handler = tmf_handler(
    _get_template_handler, auth=_AUTH, handler_name="cpq-get-template"
)
get_submission_handler = tmf_handler(
    _get_submission_handler, auth=_AUTH, handler_name="cpq-get-submission"
)

# The agreement read surface is API-key authenticated inside the core (the
# factory's auth requirement is satisfied by exempt=True — the X-Api-Key check
# is the authentication, code-reviewed against §8.6 and kept independent of the
# control API's admin JWT, D15 / build-verification point 5).
list_agreement_handler = tmf_handler(
    _list_agreement, exempt=True, handler_name="cpq-list-agreement"
)
get_agreement_handler = tmf_handler(
    _get_agreement_handler, exempt=True, handler_name="cpq-get-agreement"
)
# The agreement control endpoints are admin-JWT protected (the delivered admin
# gate), with an optional Idempotency-Key (idempotent by domain design).
seed_agreement_handler = tmf_handler(
    _seed_agreement,
    auth=_AUTH,
    idempotency=IdempotencySpec(required=False),
    handler_name="cpq-seed-agreement",
)
set_agreement_state_handler = tmf_handler(
    _set_agreement_state_handler,
    auth=_AUTH,
    idempotency=IdempotencySpec(required=False),
    handler_name="cpq-set-agreement-state",
)


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

type _RouteHandler = Callable[[dict[str, Any], Any], dict[str, Any]]

#: ``segments → {method: handler}`` for the control API (base path
#: ``/_sim/cpq``; the ``*`` segment matches one id). The admin-JWT auth is on
#: each per-route ``tmf_handler``.
_ROUTES: dict[tuple[str, ...], dict[str, _RouteHandler]] = {
    ("config",): {"GET": get_config_handler, "PUT": put_config_handler},
    ("scenario",): {"PUT": select_scenario_handler},
    ("scenarios",): {"GET": list_scenarios_handler},
    ("templates",): {"GET": list_templates_handler},
    ("templates", "*"): {"GET": get_template_handler},
    ("submissions",): {
        "POST": create_submission_handler,
        "GET": list_submissions_handler,
    },
    ("submissions", "*"): {"GET": get_submission_handler},
    ("reset",): {"POST": reset_handler},
    ("seed",): {"POST": seed_handler},
    ("agreements",): {"POST": seed_agreement_handler},
    ("agreements", "*", "state"): {"PUT": set_agreement_state_handler},
}

#: ``segments → {method: handler}`` for the TMF651 Agreement read surface (base
#: path ``/tmf-api/agreementManagement/v5``). These are a **separate** route
#: family from the control API: the dispatch routes each base path to its own
#: table, so the agreementApiKey surface and the admin-JWT control surface are
#: independently enforced (D15 / build-verification point 5 — no auth
#: fall-through in either direction).
_AGREEMENT_ROUTES: dict[tuple[str, ...], dict[str, _RouteHandler]] = {
    ("agreement",): {"GET": list_agreement_handler},
    ("agreement", "*"): {"GET": get_agreement_handler},
}


def _http(event: Any) -> dict[str, Any]:
    context = event.get("requestContext") if isinstance(event, dict) else None
    http = context.get("http") if isinstance(context, dict) else None
    return http if isinstance(http, dict) else {}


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


def _match_route(
    routes: dict[tuple[str, ...], dict[str, _RouteHandler]], segments: list[str]
) -> tuple[dict[str, _RouteHandler] | None, str | None]:
    """``(route, path_id)`` for ``segments`` against one route table, or
    ``(None, None)`` when nothing matches. An exact segment tuple wins; then a
    2-segment ``(family, "*")`` wildcard; then a 3-segment ``(family, "*",
    suffix)`` wildcard (the ``agreements/{id}/state`` control route)."""
    if not segments:
        return None, None
    route = routes.get(tuple(segments))
    if route is not None:
        return route, None
    if len(segments) == 2 and segments[1]:
        wildcard = routes.get((segments[0], "*"))
        if wildcard is not None:
            return wildcard, segments[1]
    if len(segments) == 3 and segments[1]:
        wildcard = routes.get((segments[0], "*", segments[2]))
        if wildcard is not None:
            return wildcard, segments[1]
    return None, None


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Lambda entry point: bound the body, select the per-route handler, delegate.

    Two base paths share this Lambda but are **independently authenticated**
    (D15 / build-verification point 5): the TMF651 Agreement read surface
    (``/tmf-api/agreementManagement/v5``, ``X-Api-Key``) and the control API
    (``/_sim/cpq``, admin JWT). The dispatch routes each base path to its own
    route table, so neither surface falls through to the other's auth.
    """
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

    if path.startswith(config.AGREEMENT_BASE_PATH):
        base_path = config.AGREEMENT_BASE_PATH
        routes = _AGREEMENT_ROUTES
    elif path.startswith(config.API_BASE_PATH):
        base_path = config.API_BASE_PATH
        routes = _ROUTES
    else:
        return _error_response(TmfApiError(TmfErrorKind.NOT_FOUND), headers)

    rest = path[len(base_path) :].strip("/")
    segments = [segment for segment in rest.split("/") if segment]
    route, path_id = _match_route(routes, segments)
    if route is None or method not in route:
        return _error_response(TmfApiError(TmfErrorKind.NOT_FOUND), headers)

    if _body_size(event) > MAX_BODY_BYTES:
        return _error_response(
            TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="The request body exceeds the size limit for this route",
            ),
            headers,
        )

    # Stage the path id for the per-route handler, then delegate (the route
    # handlers are tmf_handler-wrapped: auth, correlation and error mapping).
    token = _current_path_id.set(path_id)
    try:
        return route[method](event, context)
    finally:
        _current_path_id.reset(token)


def _error_response(exc: TmfApiError, headers: dict[str, str]) -> dict[str, Any]:
    status, body = tmf_error_response(exc)
    correlation = resolve_correlation_id(headers) or new_correlation_id()
    return _proxy_response(status, body, correlation)
