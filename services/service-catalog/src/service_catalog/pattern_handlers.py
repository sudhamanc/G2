"""The ``fulfillmentPattern`` handlers (design › Handlers; ADR-0006).

Thin: authenticate (factory) → authorize (mutations and dry run) → parse → one
:class:`~service_catalog.patterns.PatternService` / ``DryRunService`` call → map.
``InvalidPattern`` errors carry ``errors[]`` and ``@type: PatternValidationError``
(through :class:`~service_catalog.patterns.PatternInvalidError`). Reads return a
weak ``ETag`` (published versions are immutable, so clients may cache them).
"""

from __future__ import annotations

from typing import Any

from galaxy_common import (
    IdempotencySpec,
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    tmf_handler,
)
from galaxy_common.auth import current_caller

from service_catalog import deps, web
from service_catalog.common import invalid_input
from service_catalog.config import API_BASE_PATH, auth_config

__all__ = [
    "create_handler",
    "dry_run_handler",
    "item_handler",
    "list_handler",
    "pattern_body",
]

RESOURCE = "fulfillmentPattern"
_ALLOWED_FIELDS = frozenset(
    {
        "id", "href", "@type", "name", "description", "serviceSpecification", "version",
        "lifecycleStatus", "dslVersion", "stepCount", "dryRunValidated", "contentSha256",
        "steps", "createdAt", "updatedAt",
    }
)  # fmt: skip
_REQUIRED = ("serviceSpecification", "version", "lifecycleStatus", "dslVersion")


def pattern_body(resource: dict[str, Any]) -> dict[str, Any]:
    body = web.with_identity(resource, RESOURCE, "FulfillmentPattern")
    spec = body["serviceSpecification"]
    body["serviceSpecification"] = {
        **spec,
        "href": f"{API_BASE_PATH}/serviceSpecification/{spec['id']}",
        "@type": "ServiceSpecificationRef",
    }
    return body


def _etag(resource: dict[str, Any]) -> dict[str, str]:
    return {
        "ETag": f'W/"{resource["contentSha256"][:16]}-{resource["lifecycleStatus"]}"'
    }


def list_patterns(request: TmfRequest) -> TmfResponse:
    offset, limit = web.parse_paging(request)
    fields = web.parse_fields(request, _ALLOWED_FIELDS)
    for name in ("lifecycleStatus", "serviceSpecificationId"):
        if name in request.query and not request.query[name]:
            raise invalid_input(f"{name} filter must be a non-empty string")
    total, items = deps.pattern_service().list(
        offset=offset,
        limit=limit,
        spec_id=request.query.get("serviceSpecificationId"),
        lifecycle_status=request.query.get("lifecycleStatus"),
        include_steps=fields is not None and "steps" in fields,
    )
    bodies = web.project([pattern_body(i) for i in items], fields, _REQUIRED)
    return TmfResponse(200, bodies, headers=web.page_headers(total, len(bodies)))


def create_pattern(request: TmfRequest) -> TmfResponse:
    # Patterns are not environment-scoped (design › Risks; no environment
    # column, pattern promotion deferred) — pattern authoring is dev-side
    # catalog configuration, so the evaluation carries the "dev" context
    # constant (m-2433 decision, option (c); the ADR-0026 promotion precedent).
    web.authorize_manage(environment="dev")
    body = pattern_body(deps.pattern_service().create(web.require_body(request)))
    return TmfResponse(201, body, headers={"Location": body["href"], **_etag(body)})


def get_pattern(request: TmfRequest) -> TmfResponse:
    fields = web.parse_fields(request, _ALLOWED_FIELDS)
    resource, etag = deps.pattern_service().get(web.require_uuid_id(request, RESOURCE))
    body = web.project([pattern_body(resource)], fields, _REQUIRED)[0]
    return TmfResponse(200, body, headers={"ETag": etag})


def update_pattern(request: TmfRequest) -> TmfResponse:
    fields = web.parse_fields(request, _ALLOWED_FIELDS)
    # The "dev" context constant — patterns are not environment-scoped
    # (m-2433 decision, option (c); dev-side catalog configuration).
    web.authorize_manage(web.path_id(request, RESOURCE), environment="dev")
    resource = deps.pattern_service().update(
        web.require_uuid_id(request, RESOURCE), web.require_body(request)
    )
    body = pattern_body(resource)
    return TmfResponse(
        200, web.project([body], fields, _REQUIRED)[0], headers=_etag(body)
    )


def delete_pattern(request: TmfRequest) -> TmfResponse:
    # The "dev" context constant — patterns are not environment-scoped
    # (m-2433 decision, option (c); dev-side catalog configuration).
    web.authorize_manage(web.path_id(request, RESOURCE), environment="dev")
    deps.pattern_service().delete(web.require_uuid_id(request, RESOURCE))
    return TmfResponse(204)


def item_business(request: TmfRequest) -> TmfResponse:
    method = request.method.upper()
    if method == "GET":
        return get_pattern(request)
    if method == "PATCH":
        return update_pattern(request)
    if method == "DELETE":
        return delete_pattern(request)
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


def dry_run(request: TmfRequest) -> TmfResponse:
    """``POST /fulfillmentPattern/{id}/dryRun`` — needs ``manageServiceCatalog`` (it records)."""
    # The "dev" context constant — patterns are not environment-scoped
    # (m-2433 decision, option (c); dev-side catalog configuration).
    web.authorize_manage(web.path_id(request, RESOURCE), environment="dev")
    pattern_id = web.require_uuid_id(request, RESOURCE)
    caller = current_caller()
    principal = caller.subject if caller is not None else "unknown"
    preview = deps.dry_run_service().run(
        pattern_id, web.require_body(request), principal
    )
    return TmfResponse(200, {**preview, "dryRunValidated": True})


list_handler = tmf_handler(
    list_patterns, handler_name="fulfillmentPattern.list", auth=auth_config()
)
create_handler = tmf_handler(
    create_pattern,
    idempotency=IdempotencySpec(required=True),
    handler_name="service-catalog.createPattern",
    auth=auth_config(),
)
item_handler = tmf_handler(
    item_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="service-catalog.patchPattern",
    auth=auth_config(),
)
dry_run_handler = tmf_handler(
    dry_run,
    idempotency=IdempotencySpec(required=False),
    handler_name="service-catalog.dryRun",
    auth=auth_config(),
)
