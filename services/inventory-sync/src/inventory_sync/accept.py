"""The shared idempotent accept handler + inline dispatch (design §3.2,
D1/D3 — task 4.3).

**One** accept path feeds both entries:

- the **sync** entry (``create_handler`` below) wraps the core in the
  delivered :class:`~galaxy_common.idempotency.IdempotencyGateway`
  (principal-scoped key; hit → replay the original result; a failed command
  does not consume the key);
- the **async** entry (:func:`accept_async`, run by
  :mod:`inventory_sync.consumer`) skips the gateway — the
  ``UNIQUE(idempotency_key)`` constraint is the complete cross-entry,
  cross-principal redelivery guard (D3), and the ``Idempotency-Key`` message
  attribute is **required** there (§6).

The acceptance algorithm (design §3.2): closed-payload validation →
assignment resolution (**before any write** — an unassigned type is rejected
400 ``NoSourceOfTruthAssigned`` naming the type, no instruction created) →
one ``db.transaction`` (instruction ``accepted`` + projection ``pending``
with the in-flight ref + ``OutboxWriter(InventoryUpdateStateChangeEvent)``)
→ post-commit hub publish (failure absorbed) → **inline dispatch** (bounded
by the registry read timeout, never gates the 201) with its four outcome
transitions (:func:`inventory_sync.dispatch.apply_dispatch_result`). A
``UNIQUE(idempotency_key)`` violation rolls back, loads the original
instruction and returns the original 201-shaped result — no second
instruction, no second event.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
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
from galaxy_common.policy import authorize
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from inventory_sync import deps, dispatch, events, repository, updates
from inventory_sync.config import auth_config, retry_config

__all__ = [
    "AcceptResult",
    "InventoryUpdateCreate",
    "accept_async",
    "accept_inventory_update",
    "create_handler",
]

#: The submitter command's Cedar action (design D10).
SUBMIT_ACTION = "submitInventoryUpdate"
SUBMIT_RESOURCE = "InventoryUpdate"

#: The inventory-type → input-discriminator mapping (contract ›
#: InventoryInput oneOf).
_INPUT_TYPES: dict[str, str] = {
    "product": "ProductInventoryInput",
    "service": "ServiceInventoryInput",
    "resource": "ResourceInventoryInput",
}


# --------------------------------------------------------------------------
# Closed Pydantic create models (contract › InventoryUpdateCreate; T-5)
# --------------------------------------------------------------------------


class SpecificationRef(BaseModel):
    """A catalog specification reference (contract › SpecificationRef)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    type: str | None = Field(default=None, alias="@type")
    id: str = Field(min_length=1)
    name: str | None = None
    version: str | None = None


class Characteristic(BaseModel):
    """A TMF characteristic — an opaque name/value pair (contract ›
    Characteristic; open per the contract)."""

    model_config = ConfigDict(populate_by_name=True)

    name: str = Field(min_length=1)
    valueType: str | None = None
    value: Any = None


class ProductInventoryInput(BaseModel):
    """The product-inventory reference (contract › ProductInventoryInput —
    closed)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    type: str | None = Field(default=None, alias="@type")
    productSpecification: SpecificationRef
    productCharacteristic: list[Characteristic] | None = None
    productSerialNumber: str | None = None


class ServiceInventoryInput(BaseModel):
    """The service-inventory reference (contract › ServiceInventoryInput —
    closed)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    type: str | None = Field(default=None, alias="@type")
    serviceSpecification: SpecificationRef
    serviceCharacteristic: list[Characteristic] | None = None
    serviceType: str | None = None


class ResourceInventoryInput(BaseModel):
    """The resource-inventory reference (contract › ResourceInventoryInput —
    closed)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    type: str | None = Field(default=None, alias="@type")
    resourceSpecification: SpecificationRef
    resourceCharacteristic: list[Characteristic] | None = None


class InventoryUpdateCreate(BaseModel):
    """The closed create payload (contract › InventoryUpdateCreate).

    ``extra="forbid"`` mirrors the contract's ``additionalProperties: false``:
    any key outside the allowlist — including ``state``, ``id``, ``href`` and
    ``attempts`` — is rejected with a TMF 400 naming the key (T-5). An
    accepted instruction always starts in state ``accepted``.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    type: str | None = Field(default=None, alias="@type")
    inventoryType: Literal["product", "service", "resource"]
    action: Literal["activate", "terminate"]
    orderId: str = Field(min_length=1)
    orderItemId: str = Field(min_length=1)
    siteId: str | None = Field(default=None, min_length=1)
    inventoryItemId: str | None = Field(default=None, min_length=1)
    inventory: dict[str, Any]


def validation_error(exc: ValidationError) -> TmfApiError:
    """Convert a Pydantic ValidationError to a TMF 400 naming the offender
    (the product-ordering pattern — the message names the key)."""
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
    the consumer logs (``accepted`` | ``duplicate-key``)."""

    response: TmfResponse
    outcome: str
    update_id: str


# --------------------------------------------------------------------------
# The shared accept core (design §3.2)
# --------------------------------------------------------------------------


def _resolve_assignment(inventory_type: str) -> str:
    """Resolve the type's source of truth **before any write**: an unassigned
    type is rejected 400 ``NoSourceOfTruthAssigned`` naming the type — no
    instruction created (the spec's scenario)."""

    def work(conn: Any) -> Any:
        return repository.load_assignment(conn, inventory_type)

    assignment = db.transaction(work, provider=deps.get_provider())
    system_id = assignment["system_id"] if assignment else None
    if not system_id:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="NoSourceOfTruthAssigned",
            message=(
                f"No source of truth is assigned for {inventory_type} inventory; "
                f"assign one via PUT /inventoryAssignment/{inventory_type}"
            ),
        )
    return str(system_id)


def _validate_inventory_reference(body: InventoryUpdateCreate) -> None:
    """The ``inventory`` member must match ``inventoryType`` (the @type
    discriminator); a mismatch is a 400 (design §3.2)."""
    expected = _INPUT_TYPES[body.inventoryType]
    inventory = body.inventory
    actual = inventory.get("@type")
    if actual != expected:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=(
                f"inventory '@type' '{actual}' does not match inventoryType "
                f"'{body.inventoryType}' (expected '{expected}')"
            ),
        )
    model: type[ProductInventoryInput | ServiceInventoryInput | ResourceInventoryInput]
    if body.inventoryType == "product":
        model = ProductInventoryInput
    elif body.inventoryType == "service":
        model = ServiceInventoryInput
    else:
        model = ResourceInventoryInput
    try:
        model.model_validate(inventory)
    except ValidationError as exc:
        raise validation_error(exc) from exc


def _accept(
    body_dict: dict[str, Any],
    *,
    idempotency_key: str,
    correlation_id: str,
) -> AcceptResult:
    """Steps 1–6 of the acceptance algorithm (design §3.2)."""
    # 1. Boundary validation (closed models; T-5).
    if body_dict.get("@type") not in (None, "InventoryUpdate"):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="Invalid value for '@type': must be 'InventoryUpdate'",
        )
    try:
        body = InventoryUpdateCreate.model_validate(body_dict)
    except ValidationError as exc:
        raise validation_error(exc) from exc
    _validate_inventory_reference(body)

    # 2. Assignment resolution — BEFORE any write (the spec's scenario).
    assigned_system_id = _resolve_assignment(body.inventoryType)

    # 3. The accept transaction (one DSQL transaction).
    policy = retry_config()
    created_at = datetime.now(UTC)
    site_sentinel = body.siteId or ""

    def work(conn: Any) -> tuple[str, OutboxRow, dict[str, Any]]:
        update_id = repository.insert_update(
            conn,
            idempotency_key=idempotency_key,
            inventory_type=body.inventoryType,
            action=body.action,
            order_id=body.orderId,
            order_item_id=body.orderItemId,
            site_id=body.siteId,
            inventory_item_id=body.inventoryItemId,
            payload=body_dict,
            assigned_system_id=assigned_system_id,
            confirm_by=created_at + timedelta(seconds=policy.dispatch_grace_s),
        )
        repository.upsert_projection_pending(
            conn,
            order_id=body.orderId,
            order_item_id=body.orderItemId,
            site_id=site_sentinel,
            inventory_type=body.inventoryType,
            in_flight_update_id=update_id,
        )
        update = repository.load_update(conn, update_id)
        assert update is not None  # just inserted in this transaction
        row = events.write_state_change_event(
            conn, update=update, state="accepted", correlation_id=correlation_id
        )
        return update_id, row, update

    try:
        update_id, outbox_row, update = db.transaction(
            work, provider=deps.get_provider()
        )
    except psycopg.errors.UniqueViolation:
        # The cross-entry collision (D3): rollback happened; load the original
        # and return the original result — no second instruction, no second
        # event (the outbox row rolled back with the transaction).
        original = db.transaction(
            lambda conn: repository.load_update_by_idempotency_key(
                conn, idempotency_key
            ),
            provider=deps.get_provider(),
        )
        if original is None:
            raise
        original_resource = updates.update_to_resource(original)
        return AcceptResult(
            response=TmfResponse(
                201, original_resource, headers={"Location": original_resource["href"]}
            ),
            outcome="duplicate-key",
            update_id=str(original["id"]),
        )

    # 4. After commit: publish (failure absorbed — the sweeper recovers).
    events.publish_rows([outbox_row], provider=deps.get_provider())

    # 5. The 201 always reports the creation state (`accepted`) — the inline
    #    dispatch outcome is never reflected in the response and never gates
    #    it (the HLD's NFR).
    resource = updates.update_to_resource(update)
    response = TmfResponse(201, resource, headers={"Location": resource["href"]})

    # 6. The inline dispatch (after commit, same invocation, bounded by the
    #    registry read timeout). Its outcome transitions the instruction but
    #    never affects the 201 above.
    try:
        result = dispatch.dispatch_update(update, correlation_id=correlation_id)
    except Exception as exc:  # noqa: BLE001 — a seam failure is a retryable
        # dispatch failure (the sweeper re-dispatches); never gates the 201.
        from inventory_sync.hub_adapter import ConnectorError, ConnectorResult

        result = ConnectorResult(
            status="failed",
            external_ref=None,
            data=None,
            error=ConnectorError(
                retryable=True,
                code="seam-error",
                message=f"hub seam call failed: {type(exc).__name__}",
            ),
        )
    dispatch.apply_dispatch_result(update, result, correlation_id=correlation_id)

    return AcceptResult(response=response, outcome="accepted", update_id=update_id)


# --------------------------------------------------------------------------
# The two entries
# --------------------------------------------------------------------------


def accept_inventory_update(request: TmfRequest) -> TmfResponse:
    """The sync entry's core: authorize (fail-closed Cedar), then accept.

    The raw ``Idempotency-Key`` header is the instruction's natural key (the
    gateway's principal-scoped effective key is a separate fast path); it is
    required — the delivered gateway raises 400 ``MissingIdempotencyKey``
    before this core runs when it is absent.
    """
    authorize(
        action=SUBMIT_ACTION,
        resource=SUBMIT_RESOURCE,
        resource_id=None,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="A JSON request body is required",
        )
    idempotency_key = request.headers.get("idempotency-key", "")
    if not idempotency_key:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="MissingIdempotencyKey")
    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else ""
    result = _accept(
        request.json, idempotency_key=idempotency_key, correlation_id=correlation_id
    )
    return result.response


def accept_async(
    body_dict: dict[str, Any],
    *,
    idempotency_key: str,
    correlation_id: str,
) -> AcceptResult:
    """The async entry: the **same** accept module, no gateway and no Cedar
    step (the queue policy is the authorization boundary — AR-1).

    The ``Idempotency-Key`` message attribute is required and authoritative
    (§6): absent → permanent 400-class rejection (the consumer classifies);
    the ``UNIQUE(idempotency_key)`` guard is the complete redelivery guard.
    """
    return _accept(
        body_dict, idempotency_key=idempotency_key, correlation_id=correlation_id
    )


create_handler = tmf_handler(
    accept_inventory_update,
    idempotency=IdempotencySpec(required=True),
    handler_name="inventoryUpdate.create",
    auth=auth_config(),
)
