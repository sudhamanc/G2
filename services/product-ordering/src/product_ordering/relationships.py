"""The ``productOrderItemRelationship`` handlers (design §1, D9 — task 4.5).

Galaxy-extension sub-resource path (TMF622 v5 publishes no standalone
item-relationship resource — it models ``OrderItemRelationship`` entries
nested on order items; those can also be declared at order creation):

- ``POST /productOrder/{id}/productOrderItemRelationship`` — both referenced
  items must exist **in the same order** (referenced by their caller-supplied
  item ``id``): a reference to a non-existent item — or an item of another
  order — is rejected with a TMF 400 and nothing is stored; a duplicate of an
  existing relationship (same pair, same type) is a TMF 409
  ``AlreadyProcessed``. ``Idempotency-Key`` required.
- ``GET /productOrder/{id}/productOrderItemRelationship`` — the order's
  relationships with paging, ``fields=`` and the ``productOrderItemId`` filter
  matching **from either side**.
"""

from __future__ import annotations

import uuid
from typing import Any

import psycopg
from galaxy_common import (
    IdempotencySpec,
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from product_ordering import deps, orders, repository
from product_ordering.config import API_BASE_PATH, auth_config

__all__ = ["relationship_handler"]

#: The ``fields=`` allow-list for the relationship resource (contract ›
#: ItemRelationshipFields): every attribute of
#: ``ProductOrderItemRelationship`` including the nested item-ref members.
_ALLOWED_RELATIONSHIP_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "relationshipType",
        "productOrderItem",
        "relatedProductOrderItem",
    }
)

#: The item-relationship type enum (contract › ProductOrderItemRelationshipType).
_RELATIONSHIP_TYPES = frozenset(
    {
        "migratesTo",
        "bundles",
        "bundledBy",
        "reliesOn",
        "enables",
        "requires",
        "dependsOn",
        "brings",
    }
)


class ProductOrderItemRef(BaseModel):
    """A reference to an order item (contract › ProductOrderItemRef)."""

    id: str = Field(min_length=1)


class ProductOrderItemRelationshipCreate(BaseModel):
    """The closed create payload (contract ›
    ProductOrderItemRelationshipCreate)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    type: str | None = Field(default=None, alias="@type")
    relationshipType: str
    productOrderItem: ProductOrderItemRef
    relatedProductOrderItem: ProductOrderItemRef


def relationship_to_resource(
    relationship: dict[str, Any],
    order_id: str,
    item_key_by_uuid: dict[str, str],
) -> dict[str, Any]:
    """Map a relationship row to the TMF ``ProductOrderItemRelationship``
    body (both sides named explicitly — a standalone resource must identify
    the order context)."""
    return {
        "id": relationship["id"],
        "href": (
            f"{API_BASE_PATH}/productOrder/{order_id}"
            f"/productOrderItemRelationship/{relationship['id']}"
        ),
        "@type": "ProductOrderItemRelationship",
        "relationshipType": relationship["relationship_type"],
        "productOrderItem": {
            "@type": "ProductOrderItemRef",
            "id": item_key_by_uuid[str(relationship["item_id"])],
        },
        "relatedProductOrderItem": {
            "@type": "ProductOrderItemRef",
            "id": item_key_by_uuid[str(relationship["related_item_id"])],
        },
    }


def _item_key_map(conn: Any, order_id: str) -> dict[str, str]:
    """``{item row uuid: caller-supplied item key}`` for the order."""
    order = repository.load_order(conn, order_id)
    if order is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return {str(item["id"]): str(item["item_key"]) for item in order.get("items") or []}


# --------------------------------------------------------------------------
# POST /productOrder/{id}/productOrderItemRelationship
# --------------------------------------------------------------------------


def create_relationship(request: TmfRequest) -> TmfResponse:
    """Create one item relationship (design D9 — same-order constraint)."""
    order_id = orders.path_id(request, "productOrder")
    if order_id is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    try:
        order_uuid = str(uuid.UUID(order_id))
    except ValueError as exc:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from exc
    orders.authorize_command(resource_id=order_uuid)

    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="A JSON request body is required",
        )
    try:
        body = ProductOrderItemRelationshipCreate.model_validate(request.json)
    except ValidationError as exc:
        raise orders.validation_error(exc) from exc
    if body.relationshipType not in _RELATIONSHIP_TYPES:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=(f"relationshipType '{body.relationshipType}' is not supported"),
        )
    if body.productOrderItem.id == body.relatedProductOrderItem.id:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="An item cannot be related to itself",
        )

    def work(conn: Any) -> dict[str, Any]:
        key_map = _item_key_map(conn, order_uuid)
        # Resolve both sides by their caller-supplied item id — both must
        # exist in the same order (else 400 naming the item).
        uuid_by_key = {key: item_uuid for item_uuid, key in key_map.items()}
        item_uuid = uuid_by_key.get(body.productOrderItem.id)
        related_uuid = uuid_by_key.get(body.relatedProductOrderItem.id)
        if item_uuid is None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=(
                    "productOrderItemRelationship references item "
                    f"'{body.productOrderItem.id}' which does not exist in the order"
                ),
            )
        if related_uuid is None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=(
                    "productOrderItemRelationship references item "
                    f"'{body.relatedProductOrderItem.id}' which does not exist "
                    "in the order"
                ),
            )
        # Duplicate of an existing relationship (same pair + type) → 409.
        order = repository.load_order(conn, order_uuid)
        relationships = (order or {}).get("relationships") or []
        for existing in relationships:
            if (
                str(existing["item_id"]) == item_uuid
                and str(existing["related_item_id"]) == related_uuid
                and str(existing["relationship_type"]) == body.relationshipType
            ):
                raise TmfApiError(
                    TmfErrorKind.STATE_CONFLICT,
                    reason="AlreadyProcessed",
                    message=(
                        "The item relationship already exists for this pair and type"
                    ),
                )
        try:
            relationship_id = repository.insert_item_relationship(
                conn,
                order_uuid,
                item_id=item_uuid,
                related_item_id=related_uuid,
                relationship_type=body.relationshipType,
            )
        except psycopg.errors.UniqueViolation as exc:
            # The scan above and this insert are not atomic: two concurrent
            # creates (different Idempotency-Keys) can both pass the
            # pre-check. The loser hits uq_product_order_item_rel — the
            # documented outcome is the same 409 AlreadyProcessed (CR-PO-02).
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="AlreadyProcessed",
                message=("The item relationship already exists for this pair and type"),
            ) from exc
        return {
            "id": relationship_id,
            "order_id": order_uuid,
            "item_id": item_uuid,
            "related_item_id": related_uuid,
            "relationship_type": body.relationshipType,
            "created_at": None,
        }

    relationship = db.transaction(work, provider=deps.get_provider())
    key_map = db.transaction(
        lambda conn: _item_key_map(conn, order_uuid), provider=deps.get_provider()
    )
    resource = relationship_to_resource(relationship, order_uuid, key_map)
    return TmfResponse(201, resource, headers={"Location": resource["href"]})


# --------------------------------------------------------------------------
# GET /productOrder/{id}/productOrderItemRelationship
# --------------------------------------------------------------------------


def list_relationships(request: TmfRequest) -> TmfResponse:
    """List the order's item relationships (filter matches from either side)."""
    order_id = orders.path_id(request, "productOrder")
    if order_id is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    try:
        order_uuid = str(uuid.UUID(order_id))
    except ValueError as exc:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from exc

    offset, limit = orders.parse_paging(request)
    fields = orders.parse_fields(request, _ALLOWED_RELATIONSHIP_FIELDS)
    item_filter = request.query.get("productOrderItemId")
    if item_filter is not None and not item_filter:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="productOrderItemId filter must be a non-empty string",
        )

    def work(conn: Any) -> tuple[int, list[dict[str, Any]], dict[str, str]]:
        order = repository.load_order(conn, order_uuid)
        if order is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        key_map = {
            str(item["id"]): str(item["item_key"]) for item in order.get("items") or []
        }
        total, relationships = repository.list_item_relationships(
            conn, order_uuid, item_key=item_filter, offset=offset, limit=limit
        )
        return total, relationships, key_map

    total, relationships, key_map = db.transaction(work, provider=deps.get_provider())
    items = orders.apply_fields(
        [
            relationship_to_resource(relationship, order_uuid, key_map)
            for relationship in relationships
        ],
        fields,
    )
    return TmfResponse(200, items, headers=orders.page_headers(total, len(items)))


def relationship_business(request: TmfRequest) -> TmfResponse:
    method = request.method.upper()
    if method == "POST":
        return create_relationship(request)
    if method == "GET":
        return list_relationships(request)
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


relationship_handler = tmf_handler(
    relationship_business,
    # POST requires the key; the gateway bypasses read-only methods (ICA-13),
    # so the GET list runs unwrapped even though the spec is required=True.
    idempotency=IdempotencySpec(required=True),
    handler_name="productOrder.productOrderItemRelationship",
    auth=auth_config(),
)
