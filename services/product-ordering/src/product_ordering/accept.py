"""The shared idempotent accept handler (design §3.4, D1/D3 — task 4.3).

**One** accept path feeds both entries:

- the **sync** entry (``create_handler`` below) wraps the core in the
  delivered :class:`~galaxy_common.idempotency.IdempotencyGateway`
  (principal-scoped key; hit → replay the original result; a failed command
  does not consume the key);
- the **async** entry (:func:`accept_async`, run by
  :mod:`product_ordering.consumer`) skips the gateway — the
  ``UNIQUE(external_id)`` natural-key guard is the complete redelivery guard
  on the queue path, and the ``externalId`` message attribute is **required**
  there (TM-PO-02), so every accepted async order carries a natural key.

The acceptance algorithm (design §3.4): closed-payload validation → natural
key extraction → revision guard → catalog validation (**all items, before any
write** — all-or-nothing) → one ``db.transaction`` (order ``acknowledged`` +
items + nested item relationships + ``product_spec_usage`` rows + revision row
+ ``OutboxWriter(ProductOrderCreateEvent)``) → post-commit hub publish
(failure absorbed) → 201 + ``Location`` + the resource. A ``UniqueViolation``
on ``external_id`` rolls back, loads the original and returns the original
201-shaped result — no second order, no second event.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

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
from galaxy_common.events import OutboxRow
from galaxy_common.observability import get_correlation
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from product_ordering import deps, domain, events, orders, repository
from product_ordering.config import API_BASE_PATH, auth_config

__all__ = [
    "AcceptResult",
    "accept_async",
    "create_handler",
    "create_product_order",
]

#: The item-relationship type enum (contract › ProductOrderItemRelationshipType).
_ITEM_RELATIONSHIP_TYPES = frozenset(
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


# --------------------------------------------------------------------------
# Closed Pydantic create models (contract › ProductOrderCreate; T-6)
# --------------------------------------------------------------------------


class Characteristic(BaseModel):
    """A name/value characteristic (contract › Characteristic)."""

    name: str = Field(min_length=1)
    valueType: str | None = None
    value: Any = None


class ProductSpecificationRef(BaseModel):
    """A reference to a product specification version (contract ›
    ProductSpecificationRef)."""

    id: str = Field(min_length=1)
    version: str | None = None


class ProductCreate(BaseModel):
    """A product on a create payload (contract › ProductCreate)."""

    type: str = Field(alias="@type")
    productSpecification: ProductSpecificationRef
    productCharacteristic: list[Characteristic] | None = None


class OrderItemRelationshipCreate(BaseModel):
    """An item relationship on a create payload (contract ›
    OrderItemRelationshipCreate)."""

    id: str = Field(min_length=1)
    relationshipType: str


class ItemCreate(BaseModel):
    """An order item on a create payload (contract › ProductOrderItemCreate)."""

    id: str = Field(min_length=1)
    action: Literal["add", "modify", "delete", "noChange"]
    quantity: int | None = Field(default=None, ge=1)
    product: ProductCreate
    productOrderItemRelationship: list[OrderItemRelationshipCreate] | None = None


class OrderRelationshipCreate(BaseModel):
    """An order relationship on a create payload — only ``supplements`` is
    accepted (the revision mechanism; contract › OrderRelationshipCreate)."""

    id: str = Field(min_length=1)
    relationshipType: Literal["supplements"]


class ProductOrderCreate(BaseModel):
    """The closed create payload (contract › ProductOrderCreate).

    ``extra="forbid"`` mirrors the contract's ``additionalProperties: false``:
    any key outside the allowlist — including ``state``, ``id``, ``href`` and
    ``creationDate`` — is rejected with a TMF 400 naming the key (T-6). An
    accepted order always starts in state ``acknowledged``.
    """

    model_config = ConfigDict(extra="forbid")

    type: str | None = Field(default=None, alias="@type")
    externalId: list[dict[str, Any]] | None = None
    description: str | None = None
    category: str | None = None
    priority: str | None = None
    requestedStartDate: datetime | None = None
    requestedCompletionDate: datetime | None = None
    productOrderItem: list[ItemCreate] = Field(min_length=1)
    place: list[dict[str, Any]] | None = None
    relatedParty: list[dict[str, Any]] | None = None
    billingAccount: dict[str, Any] | None = None
    orderRelationship: list[OrderRelationshipCreate] | None = None


def _validation_error(exc: ValidationError) -> TmfApiError:
    """Convert a Pydantic ValidationError to a TMF 400 naming the offender."""
    errors = exc.errors()
    if errors:
        first = errors[0]
        loc = tuple(str(part) for part in first.get("loc", ()))
        error_type = str(first.get("type", ""))
        if error_type == "extra_forbidden" and loc:
            return TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"Unknown field '{loc[0]}' is not allowed",
            )
        field = ".".join(loc) if loc else "body"
        message = str(first.get("msg", "invalid value"))
        return TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Invalid value for '{field}': {message}",
        )
    return TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")


# --------------------------------------------------------------------------
# The accept result
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class AcceptResult:
    """What one accept run produced: the 201-shaped response and the outcome
    the consumer logs (``accepted`` | ``duplicate-natural-key``)."""

    response: TmfResponse
    outcome: str
    order_id: str


# --------------------------------------------------------------------------
# The shared accept core (design §3.4)
# --------------------------------------------------------------------------


def _accept(
    body_dict: dict[str, Any],
    *,
    external_id_attribute: str | None,
    correlation_id: str,
) -> AcceptResult:
    """Steps 1–7 of the acceptance algorithm (design §3.4)."""
    # 1. Boundary validation (closed models; T-6).
    if body_dict.get("@type") not in (None, "ProductOrder"):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="Invalid value for '@type': must be 'ProductOrder'",
        )
    try:
        body = ProductOrderCreate.model_validate(body_dict)
    except ValidationError as exc:
        raise orders._validation_error(exc) from exc

    # 2. Natural key extraction (+ the async attribute rules — TM-PO-02).
    external_id = domain.extract_external_id(body.externalId)
    if external_id_attribute is not None:
        external_id = domain.require_external_id_attribute(
            external_id_attribute, external_id
        )

    # 3. Revision guard (supplements only; unknown → 404, final → 409).
    original_order_id: str | None = None
    for relationship in body.orderRelationship or []:
        try:
            resolved_original = str(uuid.UUID(relationship.id))
        except ValueError as exc:
            raise TmfApiError(TmfErrorKind.NOT_FOUND) from exc

        def load_original(conn: Any, oid: str = resolved_original) -> Any:
            return repository.load_order(conn, oid)

        original = db.transaction(load_original, provider=deps.get_provider())
        if original is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        domain.validate_revision_target(str(original["state"]))
        original_order_id = resolved_original

    # 4. Catalog validation — all items, BEFORE any write (all-or-nothing).
    catalog = deps.get_catalog_client()
    raw_items = body_dict.get("productOrderItem") or []
    for index, item in enumerate(body.productOrderItem):
        label = f"productOrderItem[{index}]"
        spec_ref = item.product.productSpecification
        try:
            version = catalog.get_version(spec_ref.id)
        except TmfApiError as exc:
            if exc.kind is TmfErrorKind.VALIDATION:
                # The catalog 404: the version does not exist — name the item.
                raise TmfApiError(
                    TmfErrorKind.VALIDATION,
                    reason="InvalidInput",
                    message=(
                        f"{label} references product specification version "
                        f"'{spec_ref.id}' which does not exist in the published "
                        "catalog"
                    ),
                ) from None
            raise
        domain.validate_item_version(
            item_label=label,
            spec_ref={"id": spec_ref.id, "version": spec_ref.version},
            version={
                "id": version.id,
                "version": version.version,
                "lifecycle_status": version.lifecycle_status,
            },
        )
        domain.validate_characteristics(
            item_label=label,
            characteristics=[
                {"name": c.name, "valueType": c.valueType, "value": c.value}
                for c in item.product.productCharacteristic or []
            ],
            definitions=version.characteristics,
        )

    # Item-relationship shape validation (same-order constraint is checked
    # against the item set below; the type enum here).
    for index, item in enumerate(body.productOrderItem):
        for item_rel in item.productOrderItemRelationship or []:
            if item_rel.relationshipType not in _ITEM_RELATIONSHIP_TYPES:
                raise TmfApiError(
                    TmfErrorKind.VALIDATION,
                    reason="InvalidInput",
                    message=(
                        f"productOrderItem[{index}] relationshipType "
                        f"'{item_rel.relationshipType}' is not supported"
                    ),
                )

    # 5. The acceptance transaction.
    created_at = datetime.now(UTC)

    def work(conn: Any) -> tuple[str, OutboxRow, dict[str, Any]]:
        order_id = repository.insert_order(
            conn,
            external_id=external_id,
            order_payload=body_dict,
            category=body.category,
            description=body.description,
            priority=body.priority,
            requested_start_date=body.requestedStartDate,
            requested_completion_date=body.requestedCompletionDate,
        )
        # Items (per-order item_key uniqueness — a duplicate → 400 naming it).
        item_ids: dict[str, str] = {}
        for index, item in enumerate(body.productOrderItem):
            if item.id in item_ids:
                raise TmfApiError(
                    TmfErrorKind.VALIDATION,
                    reason="InvalidInput",
                    message=f"Duplicate item id '{item.id}' (productOrderItem[{index}])",
                )
            raw_item = raw_items[index] if index < len(raw_items) else {}
            try:
                item_ids[item.id] = repository.insert_item(
                    conn,
                    order_id,
                    item_key=item.id,
                    action=item.action,
                    quantity=item.quantity,
                    product_specification_id=item.product.productSpecification.id,
                    product_specification_version=(
                        item.product.productSpecification.version
                    ),
                    item_payload=raw_item,
                )
            except psycopg.errors.UniqueViolation as exc:
                raise TmfApiError(
                    TmfErrorKind.VALIDATION,
                    reason="InvalidInput",
                    message=f"Duplicate item id '{item.id}' (productOrderItem[{index}])",
                ) from exc
        # Nested item relationships — each entry's id must reference an item
        # of the same order (else 400, nothing stored). All items are inserted
        # first, so a forward reference to a later item resolves too.
        for index, item in enumerate(body.productOrderItem):
            for relationship in item.productOrderItemRelationship or []:
                if relationship.id == item.id:
                    raise TmfApiError(
                        TmfErrorKind.VALIDATION,
                        reason="InvalidInput",
                        message=(f"productOrderItem[{index}] cannot relate to itself"),
                    )
                if relationship.id not in item_ids:
                    raise TmfApiError(
                        TmfErrorKind.VALIDATION,
                        reason="InvalidInput",
                        message=(
                            "productOrderItemRelationship references item "
                            f"'{relationship.id}' which does not exist in the order"
                        ),
                    )
                repository.insert_item_relationship(
                    conn,
                    order_id,
                    item_id=item_ids[item.id],
                    related_item_id=item_ids[relationship.id],
                    relationship_type=relationship.relationshipType,
                )
        # product_spec_usage rows — one per distinct referenced version
        # (D10/ADR-0009; seam columns only).
        distinct_versions = sorted(
            {item.product.productSpecification.id for item in body.productOrderItem}
        )
        for spec_id in distinct_versions:
            repository.insert_spec_usage(
                conn, specification_id=spec_id, order_id=order_id
            )
        # The revision link (D8).
        if original_order_id is not None:
            repository.insert_revision(
                conn, original_order_id=original_order_id, revision_order_id=order_id
            )
        # The create event — same transaction (exactly one per acceptance).
        resource = _build_resource(
            order_id=order_id,
            body=body,
            body_dict=body_dict,
            created_at=created_at,
        )
        row = events.write_create_event(
            conn, order_id=order_id, resource=resource, correlation_id=correlation_id
        )
        return order_id, row, resource

    try:
        order_id, outbox_row, resource = db.transaction(
            work, provider=deps.get_provider()
        )
    except psycopg.errors.UniqueViolation:
        # The cross-entry natural-key collision (D3): rollback happened; load
        # the original and return the original result — no second order, no
        # second event (the outbox row rolled back with the transaction).
        if external_id is None:
            raise
        original = db.transaction(
            lambda conn: repository.load_order_by_external_id(conn, external_id),
            provider=deps.get_provider(),
        )
        if original is None:
            raise
        original_resource = orders.order_to_resource(original)
        return AcceptResult(
            response=TmfResponse(
                201, original_resource, headers={"Location": original_resource["href"]}
            ),
            outcome="duplicate-natural-key",
            order_id=str(original["id"]),
        )

    # 6. After commit: publish (failure absorbed — the sweeper recovers).
    events.publish_rows([outbox_row], provider=deps.get_provider())

    # 7. 201 + Location + the order resource.
    return AcceptResult(
        response=TmfResponse(201, resource, headers={"Location": resource["href"]}),
        outcome="accepted",
        order_id=order_id,
    )


def _build_resource(
    *,
    order_id: str,
    body: ProductOrderCreate,
    body_dict: dict[str, Any],
    created_at: datetime,
) -> dict[str, Any]:
    """The accepted ``ProductOrder`` resource as returned (and as carried by
    ``ProductOrderCreateEvent`` — the full resource, AR-6)."""
    href = f"{API_BASE_PATH}/productOrder/{order_id}"
    resource: dict[str, Any] = {
        "id": order_id,
        "href": href,
        "@type": "ProductOrder",
        "state": "acknowledged",
    }
    for key in (
        "externalId",
        "description",
        "category",
        "priority",
        "place",
        "relatedParty",
        "billingAccount",
        "orderRelationship",
    ):
        value = body_dict.get(key)
        if value is not None:
            resource[key] = value
    if body.requestedStartDate is not None:
        resource["requestedStartDate"] = body.requestedStartDate.isoformat()
    if body.requestedCompletionDate is not None:
        resource["requestedCompletionDate"] = body.requestedCompletionDate.isoformat()
    raw_items = body_dict.get("productOrderItem") or []
    items_resource: list[dict[str, Any]] = []
    for index, item in enumerate(body.productOrderItem):
        item_resource: dict[str, Any] = {"id": item.id, "action": item.action}
        if item.quantity is not None:
            item_resource["quantity"] = item.quantity
        raw_item = raw_items[index] if index < len(raw_items) else {}
        product = raw_item.get("product")
        if isinstance(product, dict):
            item_resource["product"] = product
        if item.productOrderItemRelationship:
            item_resource["productOrderItemRelationship"] = [
                {"id": rel.id, "relationshipType": rel.relationshipType}
                for rel in item.productOrderItemRelationship
            ]
        items_resource.append(item_resource)
    resource["productOrderItem"] = items_resource
    resource["creationDate"] = created_at.isoformat()
    return resource


# --------------------------------------------------------------------------
# The two entries
# --------------------------------------------------------------------------


def create_product_order(request: TmfRequest) -> TmfResponse:
    """The sync entry's core: authorize (fail-closed Cedar), then accept."""
    orders._authorize()
    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="A JSON request body is required",
        )
    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else ""
    result = _accept(
        request.json, external_id_attribute=None, correlation_id=correlation_id
    )
    return result.response


def accept_async(
    body_dict: dict[str, Any],
    *,
    external_id_attribute: str | None,
    correlation_id: str,
) -> AcceptResult:
    """The async entry: the **same** accept module, no gateway and no Cedar
    step (the queue policy is the authorization boundary — AR-1).

    The ``externalId`` message attribute is required and authoritative
    (TM-PO-02): absent → permanent 400-class rejection; mismatch → 400.
    """
    return _accept(
        body_dict,
        external_id_attribute=external_id_attribute,
        correlation_id=correlation_id,
    )


create_handler = tmf_handler(
    create_product_order,
    idempotency=IdempotencySpec(required=True),
    handler_name="productOrder.create",
    auth=auth_config(),
)
