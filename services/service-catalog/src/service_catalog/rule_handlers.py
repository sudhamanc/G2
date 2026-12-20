"""The ``decompositionRule`` handlers and ``POST /decompositionEvaluation``.

Thin: authenticate (factory) → authorize (mutations; reads and evaluation are
authentication-only) → parse → one service call → map. Rule create/patch forward
the caller's bearer token to product-catalog (ADR-0005); it is never logged.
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

from service_catalog import deps, web
from service_catalog.common import invalid_input
from service_catalog.config import auth_config

__all__ = [
    "create_handler",
    "evaluation_handler",
    "item_handler",
    "list_handler",
    "rule_body",
]

RESOURCE = "decompositionRule"
_ALLOWED_FIELDS = frozenset(
    {
        "id", "href", "@type", "productSpecificationVersionId", "versionNumber",
        "lifecycleStatus", "conditionVersion", "condition", "targets", "createdAt", "updatedAt",
    }
)  # fmt: skip
_REQUIRED = (
    "productSpecificationVersionId",
    "versionNumber",
    "lifecycleStatus",
    "conditionVersion",
    "targets",
)


def rule_body(resource: dict[str, Any]) -> dict[str, Any]:
    return web.with_identity(resource, RESOURCE, "DecompositionRule")


def list_rules(request: TmfRequest) -> TmfResponse:
    offset, limit = web.parse_paging(request)
    fields = web.parse_fields(request, _ALLOWED_FIELDS)
    for name in ("productSpecificationVersionId", "lifecycleStatus", "environment"):
        if name in request.query and not request.query[name]:
            raise invalid_input(f"{name} filter must be a non-empty string")
    total, items = deps.rule_service().list(
        offset=offset,
        limit=limit,
        product_spec_id=request.query.get("productSpecificationVersionId"),
        lifecycle_status=request.query.get("lifecycleStatus"),
        environment=request.query.get("environment"),
    )
    bodies = web.project([rule_body(i) for i in items], fields, _REQUIRED)
    return TmfResponse(200, bodies, headers=web.page_headers(total, len(bodies)))


def create_rule(request: TmfRequest) -> TmfResponse:
    body_dict = web.require_body(request)
    # The create evaluation carries the payload's environment (default dev) so
    # the dev-only forbid can fire on create (TEST-CAT-4, board m-2410).
    environment = (
        (body_dict.get("environment") or "dev")
        if isinstance(body_dict, dict)
        else "dev"
    )
    web.authorize_manage(environment=environment)
    resource = deps.rule_service().create(
        body_dict,
        authorization=web.bearer(request),
        correlation_id=web.correlation_id(),
        traceparent=request.headers.get("traceparent"),
    )
    body = rule_body(resource)
    return TmfResponse(201, body, headers={"Location": body["href"]})


def get_rule(request: TmfRequest) -> TmfResponse:
    fields = web.parse_fields(request, _ALLOWED_FIELDS)
    resource = deps.rule_service().get(web.require_uuid_id(request, RESOURCE))
    return TmfResponse(200, web.project([rule_body(resource)], fields, _REQUIRED)[0])


def update_rule(request: TmfRequest) -> TmfResponse:
    fields = web.parse_fields(request, _ALLOWED_FIELDS)
    web.authorize_manage(web.path_id(request, RESOURCE))
    resource = deps.rule_service().update(
        web.require_uuid_id(request, RESOURCE),
        web.require_body(request),
        authorization=web.bearer(request),
        correlation_id=web.correlation_id(),
        traceparent=request.headers.get("traceparent"),
    )
    return TmfResponse(200, web.project([rule_body(resource)], fields, _REQUIRED)[0])


def delete_rule(request: TmfRequest) -> TmfResponse:
    web.authorize_manage(web.path_id(request, RESOURCE))
    deps.rule_service().delete(web.require_uuid_id(request, RESOURCE))
    return TmfResponse(204)


def item_business(request: TmfRequest) -> TmfResponse:
    method = request.method.upper()
    if method == "GET":
        return get_rule(request)
    if method == "PATCH":
        return update_rule(request)
    if method == "DELETE":
        return delete_rule(request)
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


def evaluate(request: TmfRequest) -> TmfResponse:
    """``POST /decompositionEvaluation`` — authentication only, read-only, bounded."""
    return TmfResponse(
        200, deps.evaluation_service().evaluate(web.require_body(request))
    )


list_handler = tmf_handler(
    list_rules, handler_name="decompositionRule.list", auth=auth_config()
)
create_handler = tmf_handler(
    create_rule,
    idempotency=IdempotencySpec(required=True),
    handler_name="service-catalog.createRule",
    auth=auth_config(),
)
item_handler = tmf_handler(
    item_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="service-catalog.patchRule",
    auth=auth_config(),
)
evaluation_handler = tmf_handler(
    evaluate, handler_name="decompositionEvaluation", auth=auth_config()
)
