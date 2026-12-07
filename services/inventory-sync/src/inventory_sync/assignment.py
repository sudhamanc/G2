"""Assignment list/get/replace handlers (design §1, §5 — task 4.5).

- ``GET /inventoryAssignment`` — always all three types (assigned or the
  explicit unassigned marker ``systemId: null``);
- ``GET /inventoryAssignment/{type}`` — unknown type → 404;
- ``PUT /inventoryAssignment/{type}`` — closed body ``{systemId}`` only
  (``additionalProperties: false`` — a mass-assignment key is a 400 naming
  the key, T-6), full replace, idempotent, registry-entry **id** only (never
  a URL/credential; validity is enforced at dispatch by the hub — an unknown
  id fails the instruction into fallout, not the PUT).

Reads are auth-only; the replace requires the ``manageInventoryAssignment``
Cedar decision — **admin and order-operations only; system clients are
deliberately excluded** (a machine never repoints a source of truth — D10).
"""

from __future__ import annotations

from typing import Any

from galaxy_common import (
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.auth import current_caller
from galaxy_common.db import Executor
from galaxy_common.policy import authorize
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from inventory_sync import deps, repository, updates
from inventory_sync.config import API_BASE_PATH, auth_config

__all__ = ["item_handler", "list_handler", "replace_handler"]

#: The assignment command's Cedar action (design D10).
MANAGE_ACTION = "manageInventoryAssignment"
MANAGE_RESOURCE = "InventoryAssignment"

_INVENTORY_TYPES = ("product", "service", "resource")


class AssignmentReplace(BaseModel):
    """The closed ``PUT`` replace body (contract ›
    InventoryAssignmentReplace — ``additionalProperties: false``; T-6)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    type: str | None = Field(default=None, alias="@type")
    systemId: str = Field(min_length=1)


def assignment_to_resource(entry: dict[str, Any]) -> dict[str, Any]:
    """The ``InventoryAssignment`` resource (``systemId: null`` is the
    explicit unassigned marker)."""
    inventory_type = str(entry["inventory_type"])
    return {
        "id": inventory_type,
        "href": f"{API_BASE_PATH}/inventoryAssignment/{inventory_type}",
        "@type": "InventoryAssignment",
        "inventoryType": inventory_type,
        "systemId": entry.get("system_id"),
        "updatedAt": entry.get("updated_at"),
        "updatedBy": entry.get("updated_by"),
    }


def _list_core(request: TmfRequest) -> TmfResponse:
    def work(conn: Executor) -> list[dict[str, Any]]:
        return repository.list_assignments(conn)

    entries = db.transaction(work, provider=deps.get_provider())
    by_type = {str(entry["inventory_type"]): entry for entry in entries}
    # Always all three types — an unseeded type reports the unassigned
    # marker rather than disappearing from the collection.
    resources = [
        assignment_to_resource(
            by_type.get(
                inventory_type,
                {
                    "inventory_type": inventory_type,
                    "system_id": None,
                    "updated_at": None,
                    "updated_by": None,
                },
            )
        )
        for inventory_type in _INVENTORY_TYPES
    ]
    return TmfResponse(
        200,
        resources,
        headers={
            "X-Total-Count": str(len(resources)),
            "X-Result-Count": str(len(resources)),
        },
    )


def _item_core(request: TmfRequest) -> TmfResponse:
    inventory_type = updates.path_param(request, "inventoryAssignment")
    if inventory_type not in _INVENTORY_TYPES:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)

    def work(conn: Executor) -> Any:
        return repository.load_assignment(conn, inventory_type)

    entry = db.transaction(work, provider=deps.get_provider())
    if entry is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(200, assignment_to_resource(entry))


def _replace_core(request: TmfRequest) -> TmfResponse:
    inventory_type = updates.path_param(request, "inventoryAssignment")
    if inventory_type not in _INVENTORY_TYPES:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    # Fail-closed Cedar decision BEFORE any work (D10): admin and
    # order-operations only — system clients are deliberately excluded.
    authorize(
        action=MANAGE_ACTION,
        resource=MANAGE_RESOURCE,
        resource_id=inventory_type,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="A JSON request body is required",
        )
    try:
        body = AssignmentReplace.model_validate(request.json)
    except ValidationError as exc:
        errors = exc.errors()
        if errors:
            loc = tuple(str(part) for part in errors[0].get("loc", ()))
            if str(errors[0].get("type", "")) == "extra_forbidden" and loc:
                raise TmfApiError(
                    TmfErrorKind.VALIDATION,
                    reason="InvalidInput",
                    message=f"Unknown field '{loc[0]}' is not allowed",
                ) from None
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="systemId is required",
        ) from None

    caller = current_caller()
    updated_by = caller.subject if caller is not None else None

    def work(conn: Executor) -> Any:
        repository.replace_assignment(
            conn,
            inventory_type=inventory_type,
            system_id=body.systemId,
            updated_by=updated_by,
        )
        return repository.load_assignment(conn, inventory_type)

    entry = db.transaction(work, provider=deps.get_provider())
    if entry is None:  # pragma: no cover — the row is seeded for all types
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(200, assignment_to_resource(entry))


list_handler = tmf_handler(
    _list_core, handler_name="inventoryAssignment.list", auth=auth_config()
)
item_handler = tmf_handler(
    _item_core, handler_name="inventoryAssignment.get", auth=auth_config()
)
replace_handler = tmf_handler(
    _replace_core,
    handler_name="inventoryAssignment.replace",
    auth=auth_config(),
)
