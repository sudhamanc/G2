"""The integration-hub Lambda entry point — a single path-dispatching router
(design §3.1; task 4.1).

The hub stack (``infra/lib/integration-hub-stack.ts``) wires the 19 contract
operations plus the seam commands and the callback receiver to **one** Lambda
whose entry point is ``integration_hub.router.handler``. This module
dispatches by request method + path segments to the per-route
``tmf_handler`` handlers; each per-route handler then does its own full
``tmf_handler`` processing (correlation, parsing, authentication,
authorization, idempotency).

Route families (the contract's three path families):

| Family | Routes | Auth |
|---|---|---|
| Management ``/tmf-api/integrationHubManagement/v5`` | ``integrationSystem[/{id}[/versions]]``, ``mapping[/{id}[/versions|/activate|/retire]]``, ``openApiDescription[/{id}[/content]]``, ``testCall``, ``capability[/{id}]``, ``capabilityAdapter[/{id}]``, ``capabilityRoute[/{id}[/versions]]``, ``capabilityResolution`` | Cognito JWT; **fail-closed Cedar on every operation — commands and reads alike** (F-01: deny → 403 + audit, VP error → 503 + audit); add-capability-registry: mutations ``manageCapabilityRouting``, config reads ``viewCapabilityRouting``, resolution ``resolveCapability`` (F-2: authorized with no caller-supplied resource id) |
| Seam ``/invoke``, ``/poll`` | POST | M2M bearer + ``hub_caller`` gate (``enabled=true`` → else ``403 CallerNotRegistered``) |
| Receiver ``/callbacks/{systemId}`` | POST | per-entry HMAC or OAuth bearer — **never user tokens** (TM-IH-03: no JWT fallback path exists) |

Handler-side auth (no gateway authorizer — 401s keep the TMF ``Error`` body).
Unknown routes get a TMF-shaped 404.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from typing import Any

from galaxy_common import (
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    tmf_handler,
)
from galaxy_common.auth import current_caller, use_caller
from galaxy_common.handler import parse_request
from galaxy_common.idempotency import IdempotencyGateway, IdempotencySpec
from galaxy_common.observability import (
    new_correlation_id,
    resolve_correlation_id,
    use_correlation,
)
from galaxy_common.policy import authorize
from galaxy_common.tmf import tmf_error_response

from integration_hub import (
    deps,
    invoke,
    notifications,
    onboarding,
    poll,
    receiver,
    registry,
    routing,
)
from integration_hub import (
    mappings as mapping_service,
)
from integration_hub.config import auth_config

__all__ = ["handler"]

#: The Cedar actions (design D11; identity-access seeds them additively).
_MANAGE_SYSTEM = "manageIntegrationSystem"
_MANAGE_MAPPING = "manageMapping"
_VIEW_SYSTEM = "viewIntegrationSystem"
_VIEW_MAPPING = "viewMapping"

#: The capability-routing Cedar actions (add-capability-registry, design §10.2).
_MANAGE_ROUTING = "manageCapabilityRouting"
_VIEW_ROUTING = "viewCapabilityRouting"
_RESOLVE_ROUTING = "resolveCapability"

#: The Cedar resource entity types.
_RESOURCE_SYSTEM = "IntegrationSystem"
_RESOURCE_MAPPING = "Mapping"
_RESOURCE_CAPABILITY = "Capability"
_RESOURCE_ADAPTER = "CapabilityAdapter"
_RESOURCE_ROUTE = "CapabilityRoute"

#: The server-generated id shape (UUID). Path ids are bounded to this shape
#: before they are passed as the Cedar ``resource_id`` so a malformed
#: caller-supplied segment never becomes an audit target (F-2).
_UUID_PATTERN = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

_Handler = Callable[[dict[str, Any], Any], dict[str, Any]]

#: The management families this router serves.
_FAMILIES = (
    "integrationSystem",
    "mapping",
    "openApiDescription",
    "testCall",
    "capability",
    "capabilityAdapter",
    "capabilityRoute",
    "capabilityResolution",
)


# --------------------------------------------------------------------------
# Query-parameter helpers (validated before any mutation)
# --------------------------------------------------------------------------


#: The contract's query-filter enums (contracts/openapi/integration-hub.yaml ›
#: KindFilter/ModeFilter/MappingStatusFilter/MappingDirectionFilter) and the
#: ``limit`` maximum. Out-of-contract filter values are a 400 (IH-03/04), not a
#: silently-accepted 200.
_KIND_FILTER_VALUES = frozenset(
    {"fulfillment", "billing", "inventory", "party", "cpq", "agreement"}
)
_MODE_FILTER_VALUES = frozenset({"simulator", "live"})
_MAPPING_STATUS_FILTER_VALUES = frozenset({"proposed", "active", "retired"})
_MAPPING_DIRECTION_FILTER_VALUES = frozenset({"request", "response", "notification"})
_LIMIT_MAX = 1000


def _int_param(
    query: dict[str, str],
    name: str,
    *,
    default: int,
    minimum: int = 0,
    maximum: int | None = None,
) -> int:
    raw = query.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{name}: must be an integer",
        ) from None
    if value < minimum:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{name}: must be >= {minimum}",
        )
    if maximum is not None and value > maximum:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{name}: must be <= {maximum}",
        )
    return value


def _enum_param(
    query: dict[str, str], name: str, allowed: frozenset[str]
) -> str | None:
    """A contract-enum query filter: absent → None; present-but-out-of-enum →
    400 (IH-03). An empty value is out-of-enum (the enums carry no empty
    member), so it is a 400 too."""
    raw = query.get(name)
    if raw is None:
        return None
    if raw not in allowed:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{name}: must be one of {', '.join(sorted(allowed))}",
        )
    return raw


def _min_length_param(query: dict[str, str], name: str, min_length: int) -> str | None:
    """A contract string filter with ``minLength``: absent → None; present but
    too short → 400 (IH-05)."""
    raw = query.get(name)
    if raw is None:
        return None
    if len(raw) < min_length:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{name}: must be at least {min_length} characters",
        )
    return raw


def _paging_headers(total: int, count: int) -> dict[str, str]:
    return {"X-Total-Count": str(total), "X-Result-Count": str(count)}


def _authorize(action: str, resource: str, resource_id: str | None = None) -> None:
    """One fail-closed Cedar decision (F-01: reads are gated like commands)."""
    authorize(
        action=action,
        resource=resource,
        resource_id=resource_id,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _bounded_resource_id(value: str | None) -> str | None:
    """Bound a caller-supplied path id to the server-generated UUID shape
    before passing it to Cedar/audit (F-2). A value outside the shape (or no
    value) yields None — the collection decision resource, never the raw
    caller-supplied string."""
    if value is None or _UUID_PATTERN.fullmatch(value) is None:
        return None
    return value


# --------------------------------------------------------------------------
# Registry handlers (integrationSystem)
# --------------------------------------------------------------------------


def _registry_list(request: TmfRequest) -> TmfResponse:
    _authorize(_VIEW_SYSTEM, _RESOURCE_SYSTEM)
    items, total = registry.list_systems(
        kind=_enum_param(request.query, "kind", _KIND_FILTER_VALUES),
        mode=_enum_param(request.query, "mode", _MODE_FILTER_VALUES),
        offset=_int_param(request.query, "offset", default=0),
        limit=_int_param(
            request.query, "limit", default=50, minimum=1, maximum=_LIMIT_MAX
        ),
        fields=request.query.get("fields"),
    )
    return TmfResponse(
        status=200,
        body={"integrationSystem": items},
        headers=_paging_headers(total, len(items)),
    )


def _registry_create(request: TmfRequest) -> TmfResponse:
    _authorize(_MANAGE_SYSTEM, _RESOURCE_SYSTEM)
    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="a JSON body is required",
        )
    actor = _actor()
    resource = registry.create_system(request.json, actor=actor)
    return TmfResponse(
        status=201,
        body=resource,
        headers={"Location": resource["href"]},
    )


def _registry_item(request: TmfRequest, system_id: str) -> TmfResponse:
    if request.method == "GET":
        _authorize(_VIEW_SYSTEM, _RESOURCE_SYSTEM, system_id)
        return TmfResponse(
            status=200,
            body=registry.get_system(system_id, fields=request.query.get("fields")),
        )
    if request.method == "PATCH":
        _authorize(_MANAGE_SYSTEM, _RESOURCE_SYSTEM, system_id)
        if request.json is None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="a merge-patch body is required",
            )
        return TmfResponse(
            status=200,
            body=registry.patch_system(system_id, request.json, actor=_actor()),
        )
    if request.method == "DELETE":
        _authorize(_MANAGE_SYSTEM, _RESOURCE_SYSTEM, system_id)
        registry.delete_system(system_id, actor=_actor())
        return TmfResponse(status=204)
    raise TmfApiError(
        TmfErrorKind.VALIDATION, reason="InvalidInput", message="unsupported method"
    )


def _registry_versions(request: TmfRequest, system_id: str) -> TmfResponse:
    _authorize(_VIEW_SYSTEM, _RESOURCE_SYSTEM, system_id)
    items, total = registry.list_system_versions(
        system_id=system_id,
        offset=_int_param(request.query, "offset", default=0),
        limit=_int_param(
            request.query, "limit", default=50, minimum=1, maximum=_LIMIT_MAX
        ),
    )
    return TmfResponse(
        status=200,
        body={"integrationSystemVersion": items},
        headers=_paging_headers(total, len(items)),
    )


def _actor() -> str:
    caller = current_caller()
    return caller.subject if caller else "anonymous"


# --------------------------------------------------------------------------
# Mapping handlers
# --------------------------------------------------------------------------


def _mapping_list(request: TmfRequest) -> TmfResponse:
    _authorize(_VIEW_MAPPING, _RESOURCE_MAPPING)
    items, total = mapping_service.list_mappings(
        system_id=_min_length_param(request.query, "systemId", 1),
        mapping_id=_min_length_param(request.query, "id", 1),
        status=_enum_param(request.query, "status", _MAPPING_STATUS_FILTER_VALUES),
        direction=_enum_param(
            request.query, "direction", _MAPPING_DIRECTION_FILTER_VALUES
        ),
        offset=_int_param(request.query, "offset", default=0),
        limit=_int_param(
            request.query, "limit", default=50, minimum=1, maximum=_LIMIT_MAX
        ),
    )
    return TmfResponse(
        status=200, body={"mapping": items}, headers=_paging_headers(total, len(items))
    )


def _mapping_create(request: TmfRequest) -> TmfResponse:
    _authorize(_MANAGE_MAPPING, _RESOURCE_MAPPING)
    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="a JSON body is required",
        )
    resource = mapping_service.create_mapping(request.json, actor=_actor())
    return TmfResponse(
        status=201, body=resource, headers={"Location": resource["href"]}
    )


def _mapping_get(request: TmfRequest, mapping_id: str) -> TmfResponse:
    _authorize(_VIEW_MAPPING, _RESOURCE_MAPPING, mapping_id)
    version = None
    raw_version = request.query.get("version")
    if raw_version is not None:
        if raw_version == "":
            # Contract: an empty ``version`` value is 400.
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="version: must be an integer",
            )
        version = _int_param(request.query, "version", default=1, minimum=1)
    return TmfResponse(
        status=200, body=mapping_service.get_mapping(mapping_id, version=version)
    )


def _mapping_create_version(request: TmfRequest, mapping_id: str) -> TmfResponse:
    _authorize(_MANAGE_MAPPING, _RESOURCE_MAPPING, mapping_id)
    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="a JSON body is required",
        )
    resource = mapping_service.create_mapping_version(
        mapping_id, request.json, actor=_actor()
    )
    return TmfResponse(
        status=201, body=resource, headers={"Location": resource["href"]}
    )


def _mapping_activate(request: TmfRequest, mapping_id: str) -> TmfResponse:
    _authorize(_MANAGE_MAPPING, _RESOURCE_MAPPING, mapping_id)
    version = None
    if request.json and isinstance(request.json.get("version"), int):
        version = request.json["version"]
    resource = mapping_service.activate_mapping(
        mapping_id, version=version, actor=_actor()
    )
    return TmfResponse(status=200, body=resource)


def _mapping_retire(request: TmfRequest, mapping_id: str) -> TmfResponse:
    _authorize(_MANAGE_MAPPING, _RESOURCE_MAPPING, mapping_id)
    resource = mapping_service.retire_mapping(mapping_id, actor=_actor())
    return TmfResponse(status=200, body=resource)


# --------------------------------------------------------------------------
# OpenAPI description handlers
# --------------------------------------------------------------------------


def _openapi_list(request: TmfRequest) -> TmfResponse:
    _authorize(_VIEW_SYSTEM, _RESOURCE_SYSTEM)
    system_id = request.query.get("systemId")
    if not system_id:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="systemId: is required",
        )
    items, total = onboarding.list_openapi(
        system_id=system_id,
        offset=_int_param(request.query, "offset", default=0),
        limit=_int_param(
            request.query, "limit", default=50, minimum=1, maximum=_LIMIT_MAX
        ),
    )
    return TmfResponse(
        status=200,
        body={"openApiDescription": items},
        headers=_paging_headers(total, len(items)),
    )


def _openapi_create(request: TmfRequest) -> TmfResponse:
    _authorize(_MANAGE_SYSTEM, _RESOURCE_SYSTEM)
    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="a JSON body is required",
        )
    resource = onboarding.upload_openapi(request.json, actor=_actor())
    return TmfResponse(
        status=201, body=resource, headers={"Location": resource["href"]}
    )


def _openapi_get(request: TmfRequest, openapi_id: str) -> TmfResponse:
    _authorize(_VIEW_SYSTEM, _RESOURCE_SYSTEM, openapi_id)
    return TmfResponse(status=200, body=onboarding.get_openapi(openapi_id))


# --------------------------------------------------------------------------
# Test call
# --------------------------------------------------------------------------


def _test_call(request: TmfRequest) -> TmfResponse:
    _authorize(_MANAGE_SYSTEM, _RESOURCE_SYSTEM)
    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="a JSON body is required",
        )
    envelope = onboarding.create_test_call(request.json, actor=_actor())
    return TmfResponse(status=200, body=envelope)


# --------------------------------------------------------------------------
# Capability routing handlers (add-capability-registry, design §4.1)
# --------------------------------------------------------------------------


def _json_body(
    request: TmfRequest, message: str = "a JSON body is required"
) -> dict[str, Any]:
    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION, reason="InvalidInput", message=message
        )
    return request.json


def _capability_list(request: TmfRequest) -> TmfResponse:
    _authorize(_VIEW_ROUTING, _RESOURCE_CAPABILITY)
    offset, limit = routing.parse_paging(request.query)
    items, total = routing.list_capabilities(
        offset=offset, limit=limit, fields=request.query.get("fields")
    )
    return TmfResponse(
        status=200,
        body={"capability": items},
        headers=_paging_headers(total, len(items)),
    )


def _capability_create(request: TmfRequest) -> TmfResponse:
    _authorize(_MANAGE_ROUTING, _RESOURCE_CAPABILITY)
    payload = _json_body(request)
    resource = routing.create_capability(payload, actor=_actor())
    return TmfResponse(
        status=201, body=resource, headers={"Location": resource["href"]}
    )


def _capability_item(request: TmfRequest, capability_id: str) -> TmfResponse:
    _authorize(_VIEW_ROUTING, _RESOURCE_CAPABILITY, _bounded_resource_id(capability_id))
    return TmfResponse(
        status=200,
        body=routing.get_capability(capability_id, fields=request.query.get("fields")),
    )


def _capability_adapter_list(request: TmfRequest) -> TmfResponse:
    _authorize(_VIEW_ROUTING, _RESOURCE_ADAPTER)
    offset, limit = routing.parse_paging(request.query)
    capability_filter = routing.parse_capability_filter(request.query)
    items, total = routing.list_adapters(
        capability=capability_filter,
        offset=offset,
        limit=limit,
        fields=request.query.get("fields"),
    )
    return TmfResponse(
        status=200,
        body={"capabilityAdapter": items},
        headers=_paging_headers(total, len(items)),
    )


def _capability_adapter_create(request: TmfRequest) -> TmfResponse:
    _authorize(_MANAGE_ROUTING, _RESOURCE_ADAPTER)
    payload = _json_body(request)
    resource = routing.create_adapter(payload, actor=_actor())
    return TmfResponse(
        status=201, body=resource, headers={"Location": resource["href"]}
    )


def _capability_adapter_item(request: TmfRequest, adapter_id: str) -> TmfResponse:
    _authorize(_VIEW_ROUTING, _RESOURCE_ADAPTER, _bounded_resource_id(adapter_id))
    return TmfResponse(
        status=200,
        body=routing.get_adapter(adapter_id, fields=request.query.get("fields")),
    )


def _capability_route_list(request: TmfRequest) -> TmfResponse:
    _authorize(_VIEW_ROUTING, _RESOURCE_ROUTE)
    offset, limit = routing.parse_paging(request.query)
    capability_filter = routing.parse_capability_filter(request.query)
    items, total = routing.list_routes(
        capability=capability_filter,
        offset=offset,
        limit=limit,
        fields=request.query.get("fields"),
    )
    return TmfResponse(
        status=200,
        body={"capabilityRoute": items},
        headers=_paging_headers(total, len(items)),
    )


def _capability_route_create(request: TmfRequest) -> TmfResponse:
    _authorize(_MANAGE_ROUTING, _RESOURCE_ROUTE)
    payload = _json_body(request)
    resource = routing.create_route(payload, actor=_actor())
    return TmfResponse(
        status=201, body=resource, headers={"Location": resource["href"]}
    )


def _capability_route_item(request: TmfRequest, route_id: str) -> TmfResponse:
    resource_id = _bounded_resource_id(route_id)
    if request.method == "GET":
        _authorize(_VIEW_ROUTING, _RESOURCE_ROUTE, resource_id)
        return TmfResponse(
            status=200,
            body=routing.get_route(route_id, fields=request.query.get("fields")),
        )
    if request.method == "PATCH":
        _authorize(_MANAGE_ROUTING, _RESOURCE_ROUTE, resource_id)
        payload = _json_body(request, "a merge-patch body is required")
        return TmfResponse(
            status=200,
            body=routing.patch_route(route_id, payload, actor=_actor()),
        )
    raise TmfApiError(
        TmfErrorKind.VALIDATION, reason="InvalidInput", message="unsupported method"
    )


def _capability_route_versions(request: TmfRequest, route_id: str) -> TmfResponse:
    _authorize(_VIEW_ROUTING, _RESOURCE_ROUTE, _bounded_resource_id(route_id))
    offset, limit = routing.parse_paging(request.query)
    items, total = routing.list_route_versions(
        route_id=route_id,
        offset=offset,
        limit=limit,
        fields=request.query.get("fields"),
    )
    return TmfResponse(
        status=200,
        body={"capabilityRouteVersion": items},
        headers=_paging_headers(total, len(items)),
    )


def _capability_resolution(request: TmfRequest) -> TmfResponse:
    # F-2: authorize first with no caller-supplied resource id — the capability
    # query value is validated only after the allow, so an unvalidated string
    # never becomes the Cedar resource_id or the deny audit target.
    _authorize(_RESOLVE_ROUTING, _RESOURCE_CAPABILITY)
    return TmfResponse(status=200, body=routing.resolve_capability(request.query))


# --------------------------------------------------------------------------
# Seam handlers (/invoke, /poll) — M2M bearer + hub_caller gate
# --------------------------------------------------------------------------


def _caller_row() -> invoke.CallerRow:
    """Resolve the caller's ``hub_caller`` row from the verified M2M
    ``client_id`` (``enabled=true`` → else ``403 CallerNotRegistered``)."""
    caller = current_caller()
    client_id = caller.subject if caller else ""

    def work(conn: Any) -> dict[str, Any] | None:
        from integration_hub import repository

        return repository.load_caller_by_client_id(conn, client_id)

    from galaxy_common import db

    row = db.transaction(work, provider=deps.get_provider())
    if row is None:
        raise TmfApiError(
            TmfErrorKind.AUTHORIZATION,
            reason="CallerNotRegistered",
            message="the caller is not registered or not enabled in hub_caller",
        )
    return invoke.CallerRow(
        component=str(row["component"]),
        client_id=str(row["client_id"]),
        mode=str(row["mode"]),
        callback_url=row.get("callback_url"),
        receiver_secret_arn=row.get("receiver_secret_arn"),
        function_arn=row.get("function_arn"),
    )


def _invoke_core(request: TmfRequest) -> TmfResponse:
    """The seam's invoke core: hub_caller gate + the D5 idempotency wrap +
    the 12-step pipeline. Every business outcome is a ``200`` envelope (D4)."""
    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="a JSON body is required",
        )
    try:
        body = invoke.InvokeRequestModel.model_validate(request.json)
    except Exception as exc:
        first: dict[str, Any] = (getattr(exc, "errors", lambda: [{}])() or [{}])[0]
        field = ".".join(str(part) for part in first.get("loc", ())) or "body"
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{field}: {first.get('msg', 'invalid')}",
        ) from exc
    caller = _caller_row()

    def core(parsed: TmfRequest) -> dict[str, Any]:
        result = invoke.run_invoke(request=body, caller=caller)
        return {
            "statusCode": 200,
            "body": json.dumps(result.to_envelope()),
            "headers": {},
        }

    table_name = os.environ.get("IDEMPOTENCY_TABLE_NAME", "galaxy-idempotency")
    gateway = IdempotencyGateway(
        "hub.invoke",
        IdempotencySpec(
            natural_key=lambda req: (req.json or {}).get("idempotencyKey"),
            required=True,
        ),
        core,
        persistence=invoke.seam_persistence(table_name=table_name),
    )
    proxy = gateway.execute({}, None, request)
    return TmfResponse(
        status=proxy.get("statusCode", 200), body=json.loads(proxy.get("body", "{}"))
    )


def _poll_core(request: TmfRequest) -> TmfResponse:
    """The seam's poll core: hub_caller gate + the poll pipeline."""
    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="a JSON body is required",
        )
    try:
        body = poll.PollRequestModel.model_validate(request.json)
    except Exception as exc:
        first: dict[str, Any] = (getattr(exc, "errors", lambda: [{}])() or [{}])[0]
        field = ".".join(str(part) for part in first.get("loc", ())) or "body"
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{field}: {first.get('msg', 'invalid')}",
        ) from exc
    _caller_row()
    result = poll.run_poll(body)
    return TmfResponse(status=200, body=result.to_envelope())


# --------------------------------------------------------------------------
# Callback receiver (per-entry HMAC/OAuth — never user tokens, TM-IH-03)
# --------------------------------------------------------------------------


def _callback_core(request: TmfRequest) -> TmfResponse:
    system_id = _callback_system_id(request.path)
    outcome = receiver.receive_callback(
        system_id=system_id,
        headers=request.headers,
        raw_body=request.raw_body or "",
    )
    return TmfResponse(status=outcome.status, body={"result": outcome.result})


def _callback_system_id(path: str) -> str:
    segments = [segment for segment in path.split("/") if segment]
    if "callbacks" in segments:
        index = segments.index("callbacks")
        if index + 1 < len(segments):
            return segments[index + 1]
    raise TmfApiError(TmfErrorKind.NOT_FOUND, reason="NotFound")


# --------------------------------------------------------------------------
# Notification ingress (add-appointment-flowback — POST /notifications/{systemId};
# per-entry HMAC/OAuth, never user tokens; the tmf_handler correlation step
# runs, then the ordered pipeline in integration_hub.notifications)
# --------------------------------------------------------------------------


def _notification_core(request: TmfRequest) -> TmfResponse:
    system_id = _notification_system_id(request.path)
    outcome = notifications.receive_notification(
        system_id=system_id,
        headers=request.headers,
        raw_body=request.raw_body or "",
    )
    return TmfResponse(status=outcome.status, body={"result": outcome.result})


def _notification_system_id(path: str) -> str:
    segments = [segment for segment in path.split("/") if segment]
    if "notifications" in segments:
        index = segments.index("notifications")
        if index + 1 < len(segments):
            return segments[index + 1]
    raise TmfApiError(TmfErrorKind.NOT_FOUND, reason="NotFound")


# --------------------------------------------------------------------------
# Path-parameter extraction (the {id} legs) — defined before the wrappers
# that reference them
# --------------------------------------------------------------------------


def _family_path(request: TmfRequest, family: str) -> list[str]:
    """The segments after the family segment (robust to the API base path)."""
    segments = [segment for segment in request.path.split("/") if segment]
    if family in segments:
        return segments[segments.index(family) + 1 :]
    return []


def _registry_item_with_path(request: TmfRequest) -> TmfResponse:
    rest = _family_path(request, "integrationSystem")
    if len(rest) != 1:
        raise _route_not_found()
    return _registry_item(request, rest[0])


def _registry_versions_with_path(request: TmfRequest) -> TmfResponse:
    rest = _family_path(request, "integrationSystem")
    if len(rest) != 2 or rest[1] != "versions":
        raise _route_not_found()
    return _registry_versions(request, rest[0])


def _mapping_get_with_path(request: TmfRequest) -> TmfResponse:
    rest = _family_path(request, "mapping")
    if len(rest) != 1:
        raise _route_not_found()
    return _mapping_get(request, rest[0])


def _mapping_create_version_with_path(request: TmfRequest) -> TmfResponse:
    rest = _family_path(request, "mapping")
    if len(rest) != 2 or rest[1] != "versions":
        raise _route_not_found()
    return _mapping_create_version(request, rest[0])


def _mapping_activate_with_path(request: TmfRequest) -> TmfResponse:
    rest = _family_path(request, "mapping")
    if len(rest) != 2 or rest[1] != "activate":
        raise _route_not_found()
    return _mapping_activate(request, rest[0])


def _mapping_retire_with_path(request: TmfRequest) -> TmfResponse:
    rest = _family_path(request, "mapping")
    if len(rest) != 2 or rest[1] != "retire":
        raise _route_not_found()
    return _mapping_retire(request, rest[0])


def _openapi_get_with_path(request: TmfRequest) -> TmfResponse:
    rest = _family_path(request, "openApiDescription")
    if len(rest) != 1:
        raise _route_not_found()
    return _openapi_get(request, rest[0])


def _capability_item_with_path(request: TmfRequest) -> TmfResponse:
    rest = _family_path(request, "capability")
    if len(rest) != 1:
        raise _route_not_found()
    return _capability_item(request, rest[0])


def _capability_adapter_item_with_path(request: TmfRequest) -> TmfResponse:
    rest = _family_path(request, "capabilityAdapter")
    if len(rest) != 1:
        raise _route_not_found()
    return _capability_adapter_item(request, rest[0])


def _capability_route_item_with_path(request: TmfRequest) -> TmfResponse:
    rest = _family_path(request, "capabilityRoute")
    if len(rest) != 1:
        raise _route_not_found()
    return _capability_route_item(request, rest[0])


def _capability_route_versions_with_path(request: TmfRequest) -> TmfResponse:
    rest = _family_path(request, "capabilityRoute")
    if len(rest) != 2 or rest[1] != "versions":
        raise _route_not_found()
    return _capability_route_versions(request, rest[0])


def _route_not_found() -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.NOT_FOUND, reason="NotFound", message="no such route"
    )


# --------------------------------------------------------------------------
# tmf_handler wrappers (auth required-by-default, TM-02)
# --------------------------------------------------------------------------

_AUTH = auth_config()

registry_list_handler = tmf_handler(
    _registry_list, auth=_AUTH, handler_name="hub.integrationSystem.list"
)
registry_create_handler = tmf_handler(
    _registry_create,
    auth=_AUTH,
    idempotency=IdempotencySpec(required=True),
    handler_name="hub.integrationSystem.create",
)
registry_item_handler = tmf_handler(
    _registry_item_with_path, auth=_AUTH, handler_name="hub.integrationSystem.item"
)
registry_versions_handler = tmf_handler(
    _registry_versions_with_path,
    auth=_AUTH,
    handler_name="hub.integrationSystem.versions",
)

mapping_list_handler = tmf_handler(
    _mapping_list, auth=_AUTH, handler_name="hub.mapping.list"
)
mapping_create_handler = tmf_handler(
    _mapping_create,
    auth=_AUTH,
    idempotency=IdempotencySpec(required=True),
    handler_name="hub.mapping.create",
)
mapping_get_handler = tmf_handler(
    _mapping_get_with_path, auth=_AUTH, handler_name="hub.mapping.get"
)
mapping_version_handler = tmf_handler(
    _mapping_create_version_with_path,
    auth=_AUTH,
    idempotency=IdempotencySpec(required=True),
    handler_name="hub.mapping.createVersion",
)
mapping_activate_handler = tmf_handler(
    _mapping_activate_with_path,
    auth=_AUTH,
    idempotency=IdempotencySpec(required=False),
    handler_name="hub.mapping.activate",
)
mapping_retire_handler = tmf_handler(
    _mapping_retire_with_path,
    auth=_AUTH,
    idempotency=IdempotencySpec(required=False),
    handler_name="hub.mapping.retire",
)

openapi_list_handler = tmf_handler(
    _openapi_list, auth=_AUTH, handler_name="hub.openApiDescription.list"
)
openapi_create_handler = tmf_handler(
    _openapi_create,
    auth=_AUTH,
    idempotency=IdempotencySpec(required=True),
    handler_name="hub.openApiDescription.create",
)
openapi_get_handler = tmf_handler(
    _openapi_get_with_path, auth=_AUTH, handler_name="hub.openApiDescription.get"
)

# add-capability-registry (task 2.3): the capability-routing routes. The three
# creates are idempotency-wrapped (required key; principal-scoped replay;
# design §4.1 / D9); reads and the route merge-patch are not.
capability_list_handler = tmf_handler(
    _capability_list, auth=_AUTH, handler_name="hub.capability.list"
)
capability_create_handler = tmf_handler(
    _capability_create,
    auth=_AUTH,
    idempotency=IdempotencySpec(required=True),
    handler_name="hub.capability.create",
)
capability_item_handler = tmf_handler(
    _capability_item_with_path, auth=_AUTH, handler_name="hub.capability.get"
)

capability_adapter_list_handler = tmf_handler(
    _capability_adapter_list, auth=_AUTH, handler_name="hub.capabilityAdapter.list"
)
capability_adapter_create_handler = tmf_handler(
    _capability_adapter_create,
    auth=_AUTH,
    idempotency=IdempotencySpec(required=True),
    handler_name="hub.capabilityAdapter.create",
)
capability_adapter_item_handler = tmf_handler(
    _capability_adapter_item_with_path,
    auth=_AUTH,
    handler_name="hub.capabilityAdapter.get",
)

capability_route_list_handler = tmf_handler(
    _capability_route_list, auth=_AUTH, handler_name="hub.capabilityRoute.list"
)
capability_route_create_handler = tmf_handler(
    _capability_route_create,
    auth=_AUTH,
    idempotency=IdempotencySpec(required=True),
    handler_name="hub.capabilityRoute.create",
)
capability_route_item_handler = tmf_handler(
    _capability_route_item_with_path,
    auth=_AUTH,
    handler_name="hub.capabilityRoute.item",
)
capability_route_versions_handler = tmf_handler(
    _capability_route_versions_with_path,
    auth=_AUTH,
    handler_name="hub.capabilityRoute.versions",
)
capability_resolution_handler = tmf_handler(
    _capability_resolution,
    auth=_AUTH,
    handler_name="hub.capabilityResolution.resolve",
)


def content_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """The ``GET …/{id}/content`` route — a **custom** handler, not a
    ``tmf_handler``: the factory serializes every body as JSON and forces
    ``content-type: application/json``, but the stored document must be
    served verbatim as its upload format's explicit content type
    (``application/yaml`` / ``application/json`` — never ``text/html``) plus
    ``X-Content-Type-Options: nosniff`` (F-05). The factory's guarantees
    (correlation, parse, handler-side auth, TMF-shaped errors) are reproduced
    here explicitly."""
    raw_headers = event.get("headers") if isinstance(event, dict) else None
    lowered = (
        {str(k).lower(): str(v) for k, v in raw_headers.items()}
        if isinstance(raw_headers, dict)
        else {}
    )
    correlation_id = resolve_correlation_id(lowered) or new_correlation_id()
    with use_correlation(correlation_id), use_caller(None):
        try:
            request = parse_request(event)
        except Exception:  # noqa: BLE001 - contained generic 400 (the
            return _proxy(
                400, _tmf_error_body("400", "InvalidInput")
            )  # factory's own pattern).
        try:
            from galaxy_common.auth import authenticate

            authenticate(event, _AUTH)
        except TmfApiError as exc:
            status, body = tmf_error_response(exc)
            return _proxy(status, body)
        try:
            rest = _family_path(request, "openApiDescription")
            if len(rest) != 2 or rest[1] != "content":
                raise _route_not_found()
            _authorize(_VIEW_SYSTEM, _RESOURCE_SYSTEM, rest[0])
            content, content_type = onboarding.get_content(rest[0])
            return {
                "statusCode": 200,
                "body": content.decode("utf-8"),
                "headers": {
                    "content-type": content_type,
                    "x-content-type-options": "nosniff",
                    "x-correlation-id": correlation_id,
                },
            }
        except TmfApiError as exc:
            status, body = tmf_error_response(exc)
            return _proxy(status, body)
        except Exception:  # noqa: BLE001 - contained TMF-shaped 500 with no
            return _proxy(
                500, _tmf_error_body("500", "InternalServerError")
            )  # internal detail (RC-02).


def _proxy(status: int, body: dict[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status,
        "body": json.dumps(body),
        "headers": {"content-type": "application/json"},
    }


def _tmf_error_body(code: str, reason: str) -> dict[str, Any]:
    from galaxy_common.tmf import TmfError

    return TmfError(code=code, reason=reason).to_tmf_dict()


test_call_handler = tmf_handler(
    _test_call,
    auth=_AUTH,
    idempotency=IdempotencySpec(required=True),
    handler_name="hub.testCall.create",
)

invoke_handler = tmf_handler(_invoke_core, auth=_AUTH, handler_name="hub.invoke")
poll_handler = tmf_handler(_poll_core, auth=_AUTH, handler_name="hub.poll")

# The callback receiver authenticates by per-entry signature/token — never
# user tokens (TM-IH-03: no JWT fallback path exists), so the factory's
# required-by-default JWT auth does not apply; the explicit exempt decision
# is code-reviewed against §8.6 (the receiver IS authenticated — by HMAC or
# OAuth bearer, inside the core).
callback_handler = tmf_handler(_callback_core, exempt=True, handler_name="hub.callback")

# The notification ingress authenticates the same way (the shared
# verify_inbound helper — one implementation, two routes; add-appointment-
# flowback D1/TM-IH-03): exempt for the same reviewed reason.
notification_handler = tmf_handler(
    _notification_core, exempt=True, handler_name="hub.notification"
)


# --------------------------------------------------------------------------
# Dispatch
# --------------------------------------------------------------------------


def _extract_path(event: Any) -> str:
    if not isinstance(event, dict):
        return ""
    request_context = event.get("requestContext")
    http = request_context.get("http") if isinstance(request_context, dict) else None
    path = http.get("path") if isinstance(http, dict) else None
    return path if isinstance(path, str) else ""


def _extract_method(event: Any) -> str:
    if not isinstance(event, dict):
        return ""
    request_context = event.get("requestContext")
    http = request_context.get("http") if isinstance(request_context, dict) else None
    method = http.get("method") if isinstance(http, dict) else None
    return str(method).upper() if isinstance(method, str) else ""


def _match_handler(path: str, method: str) -> _Handler | None:
    """The per-route handler for ``(path, method)``, or None when no route."""
    segments = [segment for segment in path.split("/") if segment]

    # The seam commands and the receiver live at the API root.
    if segments and segments[0] == "invoke" and method == "POST" and len(segments) == 1:
        return invoke_handler
    if segments and segments[0] == "poll" and method == "POST" and len(segments) == 1:
        return poll_handler
    if (
        segments
        and segments[0] == "callbacks"
        and method == "POST"
        and len(segments) == 2
    ):
        return callback_handler
    if (
        segments
        and segments[0] == "notifications"
        and method == "POST"
        and len(segments) == 2
    ):
        return notification_handler

    # The management families (robust to the API base path).
    family_index = next(
        (index for index, segment in enumerate(segments) if segment in _FAMILIES), None
    )
    if family_index is None:
        return None
    family = segments[family_index]
    rest = segments[family_index + 1 :]

    if family == "integrationSystem":
        if not rest and method == "GET":
            return registry_list_handler
        if not rest and method == "POST":
            return registry_create_handler
        if len(rest) == 1 and method in ("GET", "PATCH", "DELETE"):
            return registry_item_handler
        if len(rest) == 2 and rest[1] == "versions" and method == "GET":
            return registry_versions_handler
        return None
    if family == "mapping":
        if not rest and method == "GET":
            return mapping_list_handler
        if not rest and method == "POST":
            return mapping_create_handler
        if len(rest) == 1 and method == "GET":
            return mapping_get_handler
        if len(rest) == 2 and rest[1] == "versions" and method == "POST":
            return mapping_version_handler
        if len(rest) == 2 and rest[1] == "activate" and method == "POST":
            return mapping_activate_handler
        if len(rest) == 2 and rest[1] == "retire" and method == "POST":
            return mapping_retire_handler
        return None
    if family == "openApiDescription":
        if not rest and method == "GET":
            return openapi_list_handler
        if not rest and method == "POST":
            return openapi_create_handler
        if len(rest) == 1 and method == "GET":
            return openapi_get_handler
        if len(rest) == 2 and rest[1] == "content" and method == "GET":
            return content_handler
        return None
    if family == "testCall":
        if not rest and method == "POST":
            return test_call_handler
        return None
    if family == "capability":
        if not rest and method == "GET":
            return capability_list_handler
        if not rest and method == "POST":
            return capability_create_handler
        if len(rest) == 1 and method == "GET":
            return capability_item_handler
        return None
    if family == "capabilityAdapter":
        if not rest and method == "GET":
            return capability_adapter_list_handler
        if not rest and method == "POST":
            return capability_adapter_create_handler
        if len(rest) == 1 and method == "GET":
            return capability_adapter_item_handler
        return None
    if family == "capabilityRoute":
        if not rest and method == "GET":
            return capability_route_list_handler
        if not rest and method == "POST":
            return capability_route_create_handler
        if len(rest) == 1 and method in ("GET", "PATCH"):
            return capability_route_item_handler
        if len(rest) == 2 and rest[1] == "versions" and method == "GET":
            return capability_route_versions_handler
        return None
    if family == "capabilityResolution":
        if not rest and method == "GET":
            return capability_resolution_handler
        return None
    return None


def _tmf_404() -> dict[str, Any]:
    status, body = tmf_error_response(
        TmfApiError(TmfErrorKind.NOT_FOUND, reason="NotFound", message="no such route")
    )
    return {"statusCode": status, "body": json.dumps(body), "headers": {}}


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """The router Lambda entry point: dispatch, else a TMF-shaped 404."""
    path = _extract_path(event)
    method = _extract_method(event)
    matched = _match_handler(path, method)
    if matched is None:
        return _tmf_404()
    return matched(event, context)
