"""The ``serviceSpecification`` handlers (TMF633 v5; design › Handlers).

Thin by design: authenticate (the factory) → authorize (mutations) → parse →
call one :class:`~service_catalog.specs.SpecService` method → map the result.

* reads are authentication-only (no Cedar call);
* every mutation makes one fail-closed ``manageServiceCatalog`` decision first;
* ``fields=`` is validated before any mutation (rc-5) and is top-level only.
"""

from __future__ import annotations

from typing import Any

from galaxy_common import (
    IdempotencySpec,
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)

from service_catalog import deps, repository, web
from service_catalog.common import invalid_input
from service_catalog.config import API_BASE_PATH, auth_config

__all__ = [
    "create_handler",
    "item_handler",
    "list_handler",
    "pattern_ref_handler",
    "spec_body",
]

RESOURCE = "serviceSpecification"
_ALLOWED_FIELDS = frozenset(
    {
        "id", "href", "@type", "@baseType", "@schemaLocation", "name", "description",
        "lifecycleStatus", "serviceRole", "version", "familyName", "fulfillable",
        "fulfillmentPatternRef", "characteristics", "createdAt", "updatedAt",
    }
)  # fmt: skip
_REQUIRED = (
    "name",
    "lifecycleStatus",
    "serviceRole",
    "version",
    "familyName",
    "fulfillable",
)


def spec_body(resource: dict[str, Any]) -> dict[str, Any]:
    """Service resource → TMF body (``href``/``@type``, pattern reference links)."""
    body = web.with_identity(resource, RESOURCE, "ServiceSpecification")
    ref = body.get("fulfillmentPatternRef")
    if ref is not None:
        body["fulfillmentPatternRef"] = {
            **ref,
            "href": f"{API_BASE_PATH}/fulfillmentPattern/{ref['id']}",
            "@type": "FulfillmentPatternRef",
        }
    return body


def _list_filters(request: TmfRequest) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for query_name, key in (
        ("lifecycleStatus", "lifecycle_status"),
        ("serviceRole", "service_role"),
        ("name", "name"),
        ("familyName", "family_name"),
        ("environment", "environment"),
    ):
        value = request.query.get(query_name)
        if value is not None and not value:
            raise invalid_input(f"{query_name} filter must be a non-empty string")
        out[key] = value
    return out


def _preread_environment(spec_id: str) -> str:
    """Read-only pre-read of the stored version's environment (Cedar context).

    An **unknown id returns ``"dev"``** so ``authorize`` passes and the
    transactional load returns 404 — the delivered validation order is
    preserved (the pre-read never reveals existence). Side-effect-free.
    Mirrors product-catalog's delivered pre-read (TM-01; board m-2423/m-2428).
    """
    return db.transaction(
        lambda conn: repository.load_spec_environment(conn, spec_id),
        provider=deps.get_provider(),
    )


def list_specifications(request: TmfRequest) -> TmfResponse:
    offset, limit = web.parse_paging(request)
    fields = web.parse_fields(request, _ALLOWED_FIELDS)
    filters = _list_filters(request)
    total, items = deps.spec_service().list(offset=offset, limit=limit, **filters)
    bodies = web.project([spec_body(i) for i in items], fields, _REQUIRED)
    return TmfResponse(200, bodies, headers=web.page_headers(total, len(bodies)))


def create_specification(request: TmfRequest) -> TmfResponse:
    body_dict = web.require_body(request)
    # The create evaluation carries the payload's environment (default dev) so
    # the dev-only forbid can fire on create (TEST-CAT-4, board m-2410; the
    # product-catalog mirror passes extra_context={"environment": ...}).
    environment = (
        (body_dict.get("environment") or "dev")
        if isinstance(body_dict, dict)
        else "dev"
    )
    web.authorize_manage(environment=environment)
    body = spec_body(deps.spec_service().create(body_dict))
    return TmfResponse(201, body, headers={"Location": body["href"]})


def get_specification(request: TmfRequest) -> TmfResponse:
    fields = web.parse_fields(request, _ALLOWED_FIELDS)
    spec = deps.spec_service().get(web.require_uuid_id(request, RESOURCE))
    return TmfResponse(200, web.project([spec_body(spec)], fields, _REQUIRED)[0])


def update_specification(request: TmfRequest) -> TmfResponse:
    # Pre-read (context fetch): the stored version's environment for the Cedar
    # context (TM-01; board m-2423/m-2428 — the product-catalog mirror). An
    # unknown id reads "dev" so authorize passes and the load 404s.
    spec_id = web.require_uuid_id(request, RESOURCE)
    environment = _preread_environment(spec_id)
    fields = web.parse_fields(request, _ALLOWED_FIELDS)  # validated before the mutation
    web.authorize_manage(spec_id, environment=environment)
    spec = deps.spec_service().update(spec_id, web.require_body(request))
    return TmfResponse(200, web.project([spec_body(spec)], fields, _REQUIRED)[0])


def delete_specification(request: TmfRequest) -> TmfResponse:
    # Pre-read (context fetch) → authorize BEFORE the load; an unknown id reads
    # "dev" so authorize passes and the load 404s (product-catalog mirror).
    spec_id = web.require_uuid_id(request, RESOURCE)
    environment = _preread_environment(spec_id)
    web.authorize_manage(spec_id, environment=environment)
    deps.spec_service().delete(spec_id)
    return TmfResponse(204)


def item_business(request: TmfRequest) -> TmfResponse:
    method = request.method.upper()
    if method == "GET":
        return get_specification(request)
    if method == "PATCH":
        return update_specification(request)
    if method == "DELETE":
        return delete_specification(request)
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


def pattern_ref_business(request: TmfRequest) -> TmfResponse:
    """``PUT``/``DELETE /serviceSpecification/{id}/fulfillmentPatternRef``."""
    method = request.method.upper()
    if method not in ("PUT", "DELETE"):
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    # Pre-read (context fetch) → fields= → authorize BEFORE the load; an unknown
    # id reads "dev" so authorize passes and the load 404s (product-catalog
    # mirror — the link mutation carries the stored spec's environment).
    spec_id = web.require_uuid_id(request, RESOURCE)
    environment = _preread_environment(spec_id)
    fields = web.parse_fields(request, _ALLOWED_FIELDS)
    web.authorize_manage(spec_id, environment=environment)
    service = deps.spec_service()
    if method == "DELETE":
        spec = service.detach_pattern(spec_id)
    else:
        body = web.require_body(request)
        if set(body) != {"id"}:
            raise invalid_input(
                "The body must be exactly {id} (a fulfillment pattern version id)"
            )
        spec = service.attach_pattern(spec_id, body["id"])
    return TmfResponse(200, web.project([spec_body(spec)], fields, _REQUIRED)[0])


list_handler = tmf_handler(
    list_specifications, handler_name="serviceSpecification.list", auth=auth_config()
)
create_handler = tmf_handler(
    create_specification,
    idempotency=IdempotencySpec(required=True),
    handler_name="service-catalog.createSpec",
    auth=auth_config(),
)
item_handler = tmf_handler(
    item_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="service-catalog.patchSpec",
    auth=auth_config(),
)
pattern_ref_handler = tmf_handler(
    pattern_ref_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="service-catalog.attach",
    auth=auth_config(),
)
