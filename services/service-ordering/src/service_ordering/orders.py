"""The ``serviceOrder`` read/update handlers (design §1, §5 — task 4.4).

- ``list`` — ``GET /serviceOrder`` (``offset``/``limit`` paging, ``state`` +
  ``productOrderId`` filters, ``fields=`` selection,
  ``X-Total-Count``/``X-Result-Count``);
- ``item`` — ``GET``/``PATCH /serviceOrder/{id}`` (merge-patch on the closed
  patchable allowlist, state-guarded).

**TMF630 conventions**: ``id``/``href``/``@type`` identity, paging headers,
``fields=`` as a **post-query projection** (unknown attribute → 400; it never
reaches the SQL text — T-7), ``PATCH`` with ``application/merge-patch+json``.

The module also owns the **resource mapping** shared by every handler:
:func:`service_order_to_resource` rebuilds the TMF ``ServiceOrder`` body from
the repository dict (typed columns + ``order_payload`` + the item table; the
``relatedEntity`` product-order link is reconstructed from the typed column).
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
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
from galaxy_common.auth import current_caller
from galaxy_common.order_scope import (
    customer_scope_for_reads,
    order_read_item_authorize,
)
from galaxy_common.policy import authorize, record_denial
from pydantic import BaseModel, ConfigDict, ValidationError

from service_ordering import deps, domain, repository
from service_ordering.config import API_BASE_PATH, auth_config

__all__ = [
    "apply_fields",
    "authorize_command",
    "item_handler",
    "list_handler",
    "page_headers",
    "parse_fields",
    "parse_paging",
    "path_id",
    "service_order_to_resource",
    "uuid_or_404",
    "validation_error",
]

_MANAGE_ACTION = "manageServiceOrder"
_MANAGE_RESOURCE = "ServiceOrder"

#: The order-read policy constants (scope-order-reads-to-assigned-customers,
#: design › Handlers › constants): the gate decision is on the collection
#: resource type, the item decision on the ``ServiceOrder`` record type.
_READ_ACTION = "readServiceOrderData"
_READ_COLLECTION_RESOURCE = "ServiceOrderCollection"
_READ_RECORD_RESOURCE = "ServiceOrder"

_logger = logging.getLogger(__name__)

#: The product-ordering base path (the ``relatedEntity`` product-order link's
#: href — contract › ServiceOrder.relatedEntity example).
_PRODUCT_ORDERING_BASE_PATH = "/tmf-api/productOrderingManagement/v5"

#: TMF630 identity + required fields always present under ``fields=``
#: selection (the projection can never produce a schema-violating body).
_IDENTITY_FIELDS = ("id", "href", "@type", "state")

#: The ``fields=`` allow-list: every attribute of the ``ServiceOrder`` schema,
#: including the nested ``serviceOrderItem``, ``service``,
#: ``serviceSpecification``, ``place``, ``serviceCharacteristic``,
#: ``relatedEntity`` and ``relatedParty`` members (contract ›
#: ServiceOrderFields). An unknown attribute is rejected with a TMF 400.
_ALLOWED_FIELDS = frozenset(
    {
        # top-level attributes
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "state",
        "category",
        "description",
        "priority",
        "requestedStartDate",
        "requestedCompletionDate",
        "orderDate",
        "lastUpdate",
        "cancellationDate",
        "cancellationReason",
        "relatedEntity",
        "relatedParty",
        "serviceOrderItem",
        # nested serviceOrderItem members
        "name",
        "action",
        "service",
        "productOrderItemId",
        "decompositionRuleVersionId",
        "decompositionRuleVersionNumber",
        "lastAppliedRevisionId",
        "pastPONR",
        "pastPonrDetails",
        # nested service members (ServiceOrderItemService)
        "serviceSpecification",
        "place",
        "serviceCharacteristic",
        # nested ServiceSpecificationRef members
        "version",
        "@referredType",
        # nested GeographicSiteRef members
        "code",
        "status",
        # nested ServiceCharacteristic members
        "valueType",
        "value",
        # nested RelatedEntity members
        "role",
        # nested RelatedParty members
        "partyOrPartyRole",
        # nested pastPonrDetails members
        "reportedBy",
        "details",
        "reportedAt",
    }
)

#: Contract paging bounds: offset minimum 0; limit minimum 1, maximum 1000.
_PAGING_OFFSET_MIN = 0
_PAGING_LIMIT_MIN = 1
_PAGING_LIMIT_MAX = 1000

#: The patchable-field allowlist (contract › ServiceOrderUpdate; T-5): any
#: other key — including ``state``, ``relatedEntity``, ``serviceOrderItem``,
#: ``id``, ``href`` and ``orderDate`` — is rejected with a 400 naming the key.
PATCHABLE_FIELDS = frozenset(
    {
        "description",
        "category",
        "priority",
        "requestedStartDate",
        "requestedCompletionDate",
        "relatedParty",
    }
)

#: States in which a patch is accepted (the state guard; every other state —
#: including final states, ``held``, ``pending`` and the cancellation states —
#: is a 409 and leaves the service order unchanged).
_PATCHABLE_STATES = frozenset({"acknowledged", "inProgress"})


# --------------------------------------------------------------------------
# Request helpers (TMF630 conventions)
# --------------------------------------------------------------------------


def path_id(request: TmfRequest, resource_name: str) -> str | None:
    """The ``{id}`` path segment following ``resource_name`` (None if absent)."""
    segments = [segment for segment in request.path.split("/") if segment]
    for index, segment in enumerate(segments):
        if segment == resource_name and index + 1 < len(segments):
            return segments[index + 1]
    return None


def uuid_or_404(value: str | None) -> uuid.UUID:
    """Parse a uuid path id; a malformed id is a 404 (no such resource)."""
    if value is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from exc


def parse_paging(request: TmfRequest) -> tuple[int, int]:
    """``(offset, limit)`` from the query, validated against the contract.

    A schema-violating value is **rejected** with a TMF 400 — there is no
    silent clamping. An **empty** value is a schema violation, not a silent
    coercion to the default.
    """
    offset_raw = request.query.get("offset")
    if offset_raw is None:
        offset = 0
    else:
        try:
            offset = int(offset_raw)
        except ValueError:
            raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput") from None
    limit_raw = request.query.get("limit")
    if limit_raw is None:
        limit = 50
    else:
        try:
            limit = int(limit_raw)
        except ValueError:
            raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput") from None
    if offset < _PAGING_OFFSET_MIN:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")
    if limit < _PAGING_LIMIT_MIN or limit > _PAGING_LIMIT_MAX:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")
    return offset, limit


def page_headers(total: int, returned: int) -> dict[str, str]:
    """The TMF630 paging response headers."""
    return {"X-Total-Count": str(total), "X-Result-Count": str(returned)}


def parse_fields(
    request: TmfRequest, allowed: frozenset[str] = _ALLOWED_FIELDS
) -> set[str] | None:
    """The ``fields=`` selection, validated against the allow-list.

    Returns None when absent. An unknown attribute is rejected with a TMF 400
    naming it. The selection is a **post-query projection** — it never reaches
    the SQL text (T-7).
    """
    fields_raw = request.query.get("fields")
    if not fields_raw:
        return None
    selected = {field.strip() for field in fields_raw.split(",") if field.strip()}
    unknown = sorted(selected - allowed)
    if unknown:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Unknown fields attribute '{unknown[0]}'",
        )
    return selected


def apply_fields(
    items: list[dict[str, Any]], fields: set[str] | None
) -> list[dict[str, Any]]:
    """``fields=`` attribute selection over a collection (post-query)."""
    if fields is None:
        return items
    keep = set(_IDENTITY_FIELDS) | fields
    return [{k: v for k, v in item.items() if k in keep} for item in items]


def apply_fields_one(item: dict[str, Any], fields: set[str] | None) -> dict[str, Any]:
    """``fields=`` attribute selection over a single resource."""
    return apply_fields([item], fields)[0]


def authorize_command(resource_id: str | None = None) -> None:
    """One fail-closed Cedar decision per command (design D13).

    Public: every command module (decomposition, cancellation, reports) calls
    this as **the** authorization gate.
    """
    authorize(
        action=_MANAGE_ACTION,
        resource=_MANAGE_RESOURCE,
        resource_id=resource_id,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


# --------------------------------------------------------------------------
# Resource mapping (shared by every handler)
# --------------------------------------------------------------------------


def item_to_resource(item: dict[str, Any]) -> dict[str, Any]:
    """Map an item row to its TMF ``ServiceOrderItem`` shape — the TMF641 v4.2
    shape plus the Galaxy traceability fields, reconstructed deterministically
    from the typed columns (design §2)."""
    service: dict[str, Any] = {
        "@type": "Service",
        "serviceSpecification": {
            "id": item["service_specification_id"],
            "@type": "ServiceSpecificationRef",
        },
    }
    if item["site_id"] is not None:
        service["place"] = [{"id": item["site_id"], "@type": "GeographicSiteRef"}]
    characteristics = item.get("characteristics") or {}
    if characteristics:
        service["serviceCharacteristic"] = [
            {"name": name, "value": value} for name, value in characteristics.items()
        ]
    body: dict[str, Any] = {
        "id": item["id"],
        "action": item["action"],
        "state": item["state"],
        "service": service,
        "productOrderItemId": item["product_order_item_id"],
        "decompositionRuleVersionId": item["rule_version_id"],
        "decompositionRuleVersionNumber": item["rule_version_number"],
        "pastPONR": bool(item["past_ponr"]),
    }
    if item["last_applied_revision_id"] is not None:
        body["lastAppliedRevisionId"] = item["last_applied_revision_id"]
    if item["past_ponr"] and item.get("ponr_details"):
        body["pastPonrDetails"] = item["ponr_details"]
    return body


def service_order_to_resource(
    order: dict[str, Any], *, include_children: bool = True
) -> dict[str, Any]:
    """Map a repository service-order dict to the TMF ``ServiceOrder`` body.

    The typed columns carry the filtered/sorted fields; ``order_payload``
    carries the order-level fields not promoted to typed columns
    (cancellationDate, cancellationReason, relatedParty); the item table
    carries the items; the ``relatedEntity`` product-order link is
    reconstructed from the typed ``product_order_id`` (design §2 — no
    redundancy, no drift).
    """
    payload = order.get("order_payload") or {}
    body: dict[str, Any] = {
        "id": order["id"],
        "href": f"{API_BASE_PATH}/serviceOrder/{order['id']}",
        "@type": "ServiceOrder",
        "state": order["state"],
    }
    for key, column in (
        ("category", "category"),
        ("description", "description"),
        ("priority", "priority"),
        ("requestedStartDate", "requested_start_date"),
        ("requestedCompletionDate", "requested_completion_date"),
    ):
        value = order.get(column)
        if value is not None:
            body[key] = _iso(value)
    for key in ("cancellationDate", "cancellationReason"):
        value = payload.get(key)
        if value is not None:
            body[key] = value
    product_order_id = order["product_order_id"]
    body["relatedEntity"] = [
        {
            "role": "productOrder",
            "@type": "ProductOrderRef",
            "id": product_order_id,
            "href": (f"{_PRODUCT_ORDERING_BASE_PATH}/productOrder/{product_order_id}"),
        }
    ]
    if payload.get("relatedParty") is not None:
        body["relatedParty"] = payload["relatedParty"]
    created_at = _iso(order.get("created_at"))
    if created_at is not None:
        body["orderDate"] = created_at
    updated_at = _iso(order.get("updated_at"))
    if updated_at is not None:
        body["lastUpdate"] = updated_at
    if include_children:
        body["serviceOrderItem"] = [
            item_to_resource(item) for item in order.get("items") or []
        ]
    return body


# --------------------------------------------------------------------------
# Read handlers (policy-decided, customer-scoped — task 4.2)
# --------------------------------------------------------------------------


def _read_gate() -> None:
    """The collection gate decision — always, before loading anything.

    An unauthorized caller cannot probe existence, and a policy outage fails
    closed before any order load (design › Handlers › shared flow step 2).
    """
    authorize(
        action=_READ_ACTION,
        resource=_READ_COLLECTION_RESOURCE,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def list_service_orders(request: TmfRequest) -> TmfResponse:
    """``GET /serviceOrder`` — paginated, filterable collection."""
    offset, limit = parse_paging(request)
    # Contract validation: the state filter is an enum; an invalid/empty value
    # is a schema violation → 400.
    if "state" in request.query:
        value = request.query["state"]
        if value not in domain.STATES:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="state filter must be one of the ServiceOrder states",
            )
    # TM-SO-02: the productOrderId filter is UUID-validated at the boundary.
    product_order_id: str | None = None
    if "productOrderId" in request.query:
        product_order_id = domain.validate_product_order_id(
            request.query["productOrderId"], field_name="productOrderId"
        )
    fields = parse_fields(request)

    _read_gate()
    scope = customer_scope_for_reads(provider=deps.get_provider())

    # Scoped caller + productOrderId filter: resolve the product order's
    # effective customer keys from the projection. Unknown, no-customer and
    # out-of-scope product orders produce the identical 403 (existence is not
    # disclosed; design › Handlers row 5, threat-model T-4). An empty scope
    # also fails this check.
    if scope is not None and product_order_id is not None:
        product_order_keys = db.transaction(
            lambda conn: repository.list_product_order_customers(
                conn, product_order_id
            ),
            provider=deps.get_provider(),
        )
        assigned = set(scope)
        if not product_order_keys or not any(
            key in assigned for key in product_order_keys
        ):
            record_denial(
                action="request.denied",
                resource=_READ_COLLECTION_RESOURCE,
                provider=deps.get_provider(),
            )
            caller = current_caller()
            _logger.warning(
                "authorization denied",
                extra={
                    "action": "request.denied",
                    "target": _READ_COLLECTION_RESOURCE,
                    "principal": caller.subject if caller is not None else None,
                },
            )
            raise TmfApiError(TmfErrorKind.AUTHORIZATION)

    # A scoped caller with no assignments and no filter sees an empty 200 page
    # with zero totals, without any count/page query.
    if scope == [] and product_order_id is None:
        return TmfResponse(200, [], headers=page_headers(0, 0))

    total, orders = db.transaction(
        lambda conn: repository.list_service_orders(
            conn,
            state=request.query.get("state"),
            product_order_id=product_order_id,
            offset=offset,
            limit=limit,
            customer_scope=scope,
        ),
        provider=deps.get_provider(),
    )

    # The collection carries the items (the contract's ServiceOrder schema
    # includes serviceOrderItem); load them per row (showcase volumes).
    def load_with_items(conn: Any, order: dict[str, Any]) -> dict[str, Any]:
        order["items"] = repository.load_items(conn, order["id"])
        return order

    orders = db.transaction(
        lambda conn: [load_with_items(conn, order) for order in orders],
        provider=deps.get_provider(),
    )
    items = apply_fields([service_order_to_resource(order) for order in orders], fields)
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


def get_service_order(request: TmfRequest) -> TmfResponse:
    """``GET /serviceOrder/{id}`` — one service order with its items.

    Flow: parse/validate (malformed path id → 404, 0 policy calls) → gate
    decision → load the order and its originating product order's effective
    customer keys in one transaction (unknown → 404) → item decision on the
    ``ServiceOrder`` record with the product order's current keys (never the
    service order's own ``relatedParty`` snapshot) → allow returns the order.
    """
    fields = parse_fields(request)
    order_id = str(uuid_or_404(path_id(request, "serviceOrder")))

    _read_gate()

    def work(conn: Any) -> tuple[dict[str, Any] | None, list[str]]:
        order = repository.load_service_order(conn, order_id)
        if order is None:
            return None, []
        keys = repository.list_product_order_customers(conn, order["product_order_id"])
        return order, keys

    order, customer_keys = db.transaction(work, provider=deps.get_provider())
    if order is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    order_read_item_authorize(
        action=_READ_ACTION,
        resource=_READ_RECORD_RESOURCE,
        resource_id=order_id,
        target_customers=customer_keys,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    return TmfResponse(200, apply_fields_one(service_order_to_resource(order), fields))


# --------------------------------------------------------------------------
# Patch handler (design §1 — closed patchable allowlist + state guard)
# --------------------------------------------------------------------------


class ServiceOrderUpdate(BaseModel):
    """The closed merge-patch payload (contract › ServiceOrderUpdate).

    ``extra="forbid"`` against the patchable allowlist
    ``{description, category, priority, requestedStartDate,
    requestedCompletionDate, relatedParty}``: any other key — including
    ``state``, ``relatedEntity``, ``serviceOrderItem``, ``id``, ``href`` and
    ``orderDate`` — is rejected with a TMF 400 naming the key, in **every**
    state (T-5).
    """

    model_config = ConfigDict(extra="forbid")

    description: str | None = None
    category: str | None = None
    priority: str | None = None
    requestedStartDate: datetime | None = None
    requestedCompletionDate: datetime | None = None
    relatedParty: list[dict[str, Any]] | None = None


def validation_error(exc: ValidationError) -> TmfApiError:
    """Convert a Pydantic ValidationError to a TMF 400 naming the offender.

    Public: shared by every handler module that validates a closed payload.
    """
    errors = exc.errors()
    if errors:
        first = errors[0]
        loc = tuple(str(part) for part in first.get("loc", ()))
        error_type = str(first.get("type", ""))
        if error_type == "extra_forbidden" and loc:
            # Name the full path for nested offenders (e.g. ``items.0.state``
            # inside a closed list payload), not just the container field
            # (DEF-SO-02).
            field = ".".join(loc)
            return TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"Unknown field '{field}' is not allowed",
            )
        field = ".".join(loc) if loc else "body"
        message = str(first.get("msg", "invalid value"))
        return TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Invalid value for '{field}': {message}",
        )
    return TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")


def update_service_order(request: TmfRequest) -> TmfResponse:
    """``PATCH /serviceOrder/{id}`` — merge-patch (patchable fields only).

    Validation order: ``fields=`` (400) → authorize (403/503) → load (404) →
    closed-payload validation (400 naming the key) → null check (400) → state
    guard (409) → apply. The closed-payload validation runs **before** the
    state guard, so a mass-assignment key (``state``, ``id``,
    ``serviceOrderItem``, an unknown key) is a 400 naming the key in **every**
    state (T-5); a valid payload on a non-patchable state is a 409 and leaves
    the order unchanged.
    """
    fields = parse_fields(request)
    order_id = str(uuid_or_404(path_id(request, "serviceOrder")))
    authorize_command(resource_id=order_id)

    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="A JSON request body is required",
        )
    try:
        body = ServiceOrderUpdate.model_validate(request.json)
    except ValidationError as exc:
        raise validation_error(exc) from exc
    # Null values are rejected (no partial-delete semantics).
    for key, value in request.json.items():
        if value is None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"Field '{key}' cannot be null in a merge-patch",
            )

    def work(conn: Any) -> None:
        order = repository.load_service_order(conn, order_id)
        if order is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        # State guard: a patch is accepted only in acknowledged/inProgress.
        if order["state"] not in _PATCHABLE_STATES:
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StateConflict",
                message=(
                    f"Service order in state '{order['state']}' cannot be "
                    "patched; state changes travel on the dedicated operations"
                ),
            )
        present = body.model_fields_set
        typed: dict[str, Any] = {}
        if "description" in present:
            typed["description"] = body.description
        if "category" in present:
            typed["category"] = body.category
        if "priority" in present:
            typed["priority"] = body.priority
        if "requestedStartDate" in present:
            typed["requestedStartDate"] = body.requestedStartDate
        if "requestedCompletionDate" in present:
            typed["requestedCompletionDate"] = body.requestedCompletionDate
        payload: dict[str, Any] | None = None
        if "relatedParty" in present:
            payload = dict(order["order_payload"])
            payload["relatedParty"] = body.relatedParty
        repository.update_service_order_content(
            conn, order_id, typed=typed, payload=payload
        )

    db.transaction(work, provider=deps.get_provider())
    order = db.transaction(
        lambda conn: repository.load_service_order(conn, order_id),
        provider=deps.get_provider(),
    )
    if order is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(200, apply_fields_one(service_order_to_resource(order), fields))


def item_business(request: TmfRequest) -> TmfResponse:
    """Dispatch one ``/serviceOrder/{id}`` request by method."""
    method = request.method.upper()
    if method == "GET":
        return get_service_order(request)
    if method == "PATCH":
        return update_service_order(request)
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


# --------------------------------------------------------------------------
# tmf_handler wiring (auth required-by-default; per-route idempotency)
# --------------------------------------------------------------------------

list_handler = tmf_handler(
    list_service_orders,
    handler_name="serviceOrder.list",
    auth=auth_config(),
)

item_handler = tmf_handler(
    item_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="serviceOrder.item",
    auth=auth_config(),
)
