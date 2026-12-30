"""The ``productOrder`` read/update handlers (design §1, §5 — task 4.4).

- ``list`` — ``GET /productOrder`` (``offset``/``limit`` paging, ``state``
  filter, ``fields=`` selection, ``X-Total-Count``/``X-Result-Count``);
- ``item`` — ``GET``/``PATCH /productOrder/{id}`` (merge-patch on the closed
  patchable allowlist, state-guarded).

**TMF630 conventions**: ``id``/``href``/``@type`` identity, paging headers,
``fields=`` as a **post-query projection** (unknown attribute → 400; it never
reaches the SQL text — T-7), ``PATCH`` with ``application/merge-patch+json``.

The module also owns the **resource mapping** shared by every handler:
:func:`order_to_resource` rebuilds the TMF ``ProductOrder`` body from the
repository dict (typed columns + ``order_payload`` + the item/relationship
tables + the synthesized ``supplementedBy`` revision entries).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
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
from galaxy_common.audit import (
    ACTOR_TYPES,
    PRODUCT_ORDERING_ACTIONS,
    PRODUCT_ORDERING_ENTITY_TYPES,
)
from galaxy_common.auth import current_caller
from galaxy_common.events import OutboxRow
from galaxy_common.observability import get_correlation
from galaxy_common.order_scope import (
    customer_scope_for_reads,
    order_read_item_authorize,
)
from galaxy_common.policy import authorize
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    ValidationError,
    field_validator,
)

from product_ordering import audit, deps, domain, events, repository, validation
from product_ordering.config import API_BASE_PATH, auth_config

__all__ = [
    "apply_fields",
    "authorize_command",
    "item_handler",
    "list_handler",
    "order_to_resource",
    "page_headers",
    "parse_fields",
    "parse_paging",
    "path_id",
    "uuid_or_404",
    "validation_error",
]

_MANAGE_ACTION = "manageProductOrder"
#: The dedicated, least-privilege Cedar action for the committed date (FOC)
#: (add-four-date-model, ADR-0041); granted only to ``orderOperations`` (admins
#: ride the delivered blanket permit).
_COMMITMENT_ACTION = "setProductOrderCommitmentDate"
_MANAGE_RESOURCE = "ProductOrder"
#: Order-read authorization (scope-order-reads-to-assigned-customers, ADR-0050):
#: every read makes the collection gate decision first, then (for a single
#: read) the record decision on ``ProductOrder`` with the order's effective
#: customer keys.
_READ_ACTION = "readProductOrderData"
_READ_COLLECTION_RESOURCE = "ProductOrderCollection"
_READ_RECORD_RESOURCE = "ProductOrder"

#: The project-management contract base path (the ``customerProject`` href
#: prefix of the ``projectReference`` Galaxy extension; contract ›
#: project-management).
_PROJECT_MANAGEMENT_BASE_PATH = "/tmf-api/projectManagement/v5"

#: TMF630 identity + required fields always present under ``fields=``
#: selection (the projection can never produce a schema-violating body).
_IDENTITY_FIELDS = ("id", "href", "@type", "state")

#: The ``fields=`` allow-list: every attribute of the ``ProductOrder`` schema,
#: including the nested ``productOrderItem``, ``place``, ``relatedParty`` and
#: ``orderRelationship`` members (contract › OrderFields). An unknown
#: attribute is rejected with a TMF 400.
_ALLOWED_FIELDS = frozenset(
    {
        # top-level attributes
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "externalId",
        "state",
        "requestedStartDate",
        "requestedCompletionDate",
        "expectedCompletionDate",
        "creationDate",
        "description",
        "category",
        "priority",
        "productOrderItem",
        "place",
        "relatedParty",
        "billingAccount",
        "orderRelationship",
        # nested productOrderItem members
        "action",
        "quantity",
        "product",
        "productOrderItemRelationship",
        # nested product members
        "name",
        "isBundle",
        "productSpecification",
        "productCharacteristic",
        # nested productSpecificationRef members (id/href are already listed
        # at the top level — ``fields=`` is a flat name allow-list)
        "version",
        "@referredType",
        # nested characteristic members
        "valueType",
        "value",
        # nested orderItemRelationship members
        "relationshipType",
        # nested place members
        "code",
        "status",
        # nested relatedParty / partyRef members
        "role",
        "partyOrPartyRole",
        # intake routing / agreement path additions (Galaxy extensions)
        "agreementReference",
        "intakePath",
        "contractedValueValidation",
        # project hierarchy additions (Galaxy extensions)
        "orderClassification",
        "parentOrderReference",
        "projectReference",
    }
)

#: Contract paging bounds: offset minimum 0; limit minimum 1, maximum 1000.
_PAGING_OFFSET_MIN = 0
_PAGING_LIMIT_MIN = 1
_PAGING_LIMIT_MAX = 1000

#: The patchable-field allowlist (contract › ProductOrderUpdate; T-5): any
#: other key — including ``state`` — is rejected with a 400 naming the key.
PATCHABLE_FIELDS = frozenset(
    {
        "description",
        "category",
        "priority",
        "requestedStartDate",
        "requestedCompletionDate",
        "expectedCompletionDate",
        "place",
        "relatedParty",
        "billingAccount",
    }
)

#: States in which a patch is accepted (the state guard; every other state —
#: including final states, ``held``, ``pending`` and the cancellation states —
#: is a 409 and leaves the order unchanged).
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
    """One fail-closed Cedar decision per command (design D12).

    Public: every command module (accept, cancellation, reports,
    relationships) calls this as **the** authorization gate (CR-PO-07).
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


def _item_resource(
    item: dict[str, Any],
    relationships: list[dict[str, Any]],
    item_key_by_uuid: dict[str, str],
) -> dict[str, Any]:
    """Map an item row to its TMF ``ProductOrderItem`` shape, nesting the
    item's relationship entries (``id`` = the related item's caller-supplied
    key — TMF622 v5 ``OrderItemRelationship``)."""
    payload = item["item_payload"]
    body: dict[str, Any] = {
        "id": item["item_key"],
        "action": item["action"],
    }
    if item["quantity"] is not None:
        body["quantity"] = item["quantity"]
    product = payload.get("product")
    if isinstance(product, dict):
        body["product"] = product
    rel_entries = [
        {
            "id": item_key_by_uuid[str(rel["related_item_id"])],
            "relationshipType": rel["relationship_type"],
        }
        for rel in relationships
        if str(rel["item_id"]) == str(item["id"])
        and str(rel["related_item_id"]) in item_key_by_uuid
    ]
    if rel_entries:
        body["productOrderItemRelationship"] = rel_entries
    # The validated installed-base reference is retrievable from the order
    # (add-installed-base-read-and-adopt task 5.3 — the typed columns; the
    # contract › ProductOrderItem.installedBaseReference).
    if item.get("installed_base_entry_id"):
        reference: dict[str, Any] = {
            "id": item["installed_base_entry_id"],
            "inventoryType": item.get("installed_base_inventory_type"),
        }
        if item.get("installed_base_source_system"):
            reference["sourceSystem"] = item["installed_base_source_system"]
        if item.get("installed_base_read_at"):
            reference["readAt"] = item["installed_base_read_at"]
        body["installedBaseReference"] = reference
    return body


def order_to_resource(
    order: dict[str, Any], *, include_children: bool = True
) -> dict[str, Any]:
    """Map a repository order dict to the TMF ``ProductOrder`` body.

    The typed columns carry the filtered/sorted fields; ``order_payload``
    carries the rest (externalId, place, relatedParty, billingAccount and the
    create-time ``orderRelationship``); the item/relationship tables carry the
    items; the revision links synthesize the ``supplementedBy`` entries so the
    relationship is retrievable from **both** orders (D8).
    """
    payload = order.get("order_payload") or {}
    body: dict[str, Any] = {
        "id": order["id"],
        "href": f"{API_BASE_PATH}/productOrder/{order['id']}",
        "@type": "ProductOrder",
        "state": order["state"],
    }
    for key in (
        "externalId",
        "place",
        "relatedParty",
        "billingAccount",
        "orderRelationship",
    ):
        value = payload.get(key)
        if value is not None:
            body[key] = value
    for key, column in (
        ("category", "category"),
        ("description", "description"),
        ("priority", "priority"),
        ("requestedStartDate", "requested_start_date"),
        ("requestedCompletionDate", "requested_completion_date"),
        ("expectedCompletionDate", "expected_completion_date"),
    ):
        value = order.get(column)
        if value is not None:
            body[key] = _iso(value)
    created_at = _iso(order.get("created_at"))
    if created_at is not None:
        body["creationDate"] = created_at
    # The intake additions (D12/D14): the agreement reference (typed columns;
    # retrievable with the order), the server-assigned intake path and the
    # contracted-value validation results (agreement path only).
    if order.get("agreement_reference_id") is not None:
        reference: dict[str, Any] = {"id": order["agreement_reference_id"]}
        if order.get("agreement_reference_href") is not None:
            reference["href"] = order["agreement_reference_href"]
        body["agreementReference"] = reference
    if order.get("intake_path") is not None:
        body["intakePath"] = order["intake_path"]
    if order.get("contracted_value_validation") is not None:
        body["contractedValueValidation"] = order["contracted_value_validation"]
    # The hierarchy additions (task 3.6): the server-assigned classification
    # and the child order's parent-order and project references (typed
    # columns; retrievable on the order and projectable via ``fields=``).
    if order.get("order_classification") is not None:
        body["orderClassification"] = order["order_classification"]
    if order.get("parent_order_id") is not None:
        body["parentOrderReference"] = {
            "id": order["parent_order_id"],
            "href": f"{API_BASE_PATH}/productOrder/{order['parent_order_id']}",
            "@type": "ProductOrderRef",
        }
    if order.get("project_external_id") is not None:
        body["projectReference"] = {
            "id": order["project_external_id"],
            "href": (
                f"{_PROJECT_MANAGEMENT_BASE_PATH}/customerProject/"
                f"{order['project_external_id']}"
            ),
            "@type": "CustomerProjectRef",
        }
    if include_children:
        relationships = order.get("relationships") or []
        item_key_by_uuid = {
            str(item["id"]): str(item["item_key"]) for item in order.get("items") or []
        }
        body["productOrderItem"] = [
            _item_resource(item, relationships, item_key_by_uuid)
            for item in order.get("items") or []
        ]
        # The original order's read carries the reverse ``supplementedBy``
        # entries for every revision (D8 — retrievable from both orders).
        revision_ids = order.get("revision_order_ids") or []
        if revision_ids:
            existing = list(body.get("orderRelationship") or [])
            existing.extend(
                {"id": revision_id, "relationshipType": "supplementedBy"}
                for revision_id in revision_ids
            )
            body["orderRelationship"] = existing
    return body


# --------------------------------------------------------------------------
# Read handlers (policy-decided, fail closed — task 3.1 / ADR-0050)
# --------------------------------------------------------------------------
# Order of checks (design › Handlers › shared flow):
#   1. parse/validate before any policy call (400/404, no Cedar call, no SQL);
#   2. collection gate decision before any load (403 deny, 503 unavailable);
#   3. customer scope (None = unrestricted unchanged SQL; [] = 200/0/0 with no
#      count/page query; otherwise the scoped predicate on both count and page);
#   4. single read: load + effective customer keys in one transaction (404
#      unknown), then the record decision with the effective key set (empty set
#      when the order has no customer);
#   5. deny/no-customer → TMF 403 with no order data; allow → 200 with fields=.


def list_product_orders(request: TmfRequest) -> TmfResponse:
    """``GET /productOrder`` — paginated, filterable collection.

    Validation (paging bounds, ``state`` enum, ``fields=`` allow-list) runs
    first, then the collection gate decision (``readProductOrderData`` on
    ``ProductOrderCollection``) before any load. A customer-scoped caller is
    filtered by the ``product_order_customer`` predicate on both the count and
    the page (``state`` combined, newest-first); an unrestricted caller keeps
    the existing query. An empty scope returns 200 with 0 items and counts 0
    without a count/page query.
    """
    offset, limit = parse_paging(request)
    # Contract validation: the state filter is an enum; an invalid/empty value
    # is a schema violation → 400.
    if "state" in request.query:
        value = request.query["state"]
        if value not in domain.STATES:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="state filter must be one of the ProductOrder states",
            )
    fields = parse_fields(request)
    authorize(
        action=_READ_ACTION,
        resource=_READ_COLLECTION_RESOURCE,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    scope = customer_scope_for_reads(provider=deps.get_provider())
    if scope is not None and not scope:
        # A customer-scoped caller with no assignments sees nothing: 200 with
        # 0 items and count 0, without touching the order store (T-2).
        return TmfResponse(200, [], headers=page_headers(0, 0))
    total, orders = db.transaction(
        lambda conn: repository.list_orders(
            conn,
            state=request.query.get("state"),
            offset=offset,
            limit=limit,
            customer_scope=scope,
        ),
        provider=deps.get_provider(),
    )
    items = apply_fields(
        [order_to_resource(order, include_children=False) for order in orders], fields
    )
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


def get_product_order(request: TmfRequest) -> TmfResponse:
    """``GET /productOrder/{id}`` — one order with its items.

    ``fields=`` and the UUID path id are validated first (a malformed id is a
    404 with no policy call). The collection gate decision runs before the
    load; ``load_order`` and the effective customer keys are read in one
    transaction (unknown → 404). The record decision on ``ProductOrder``
    carries ``resource_id`` and the sorted distinct effective keys (the empty
    set when the order has no customer), so an out-of-scope or no-customer
    order is a TMF 403 with no order data.
    """
    fields = parse_fields(request)
    order_id = str(uuid_or_404(path_id(request, "productOrder")))
    authorize(
        action=_READ_ACTION,
        resource=_READ_COLLECTION_RESOURCE,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )

    def work(conn: Any) -> tuple[dict[str, Any] | None, list[str]]:
        order = repository.load_order(conn, order_id)
        if order is None:
            return None, []
        return order, repository.list_order_customers(conn, order_id)

    order, effective_keys = db.transaction(work, provider=deps.get_provider())
    if order is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    order_read_item_authorize(
        action=_READ_ACTION,
        resource=_READ_RECORD_RESOURCE,
        resource_id=order_id,
        target_customers=effective_keys,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    return TmfResponse(200, apply_fields_one(order_to_resource(order), fields))


# --------------------------------------------------------------------------
# Patch handler (design §1 — closed patchable allowlist + state guard)
# --------------------------------------------------------------------------


class ProductOrderUpdate(BaseModel):
    """The closed merge-patch payload (contract › ProductOrderUpdate).

    ``extra="forbid"`` against the patchable allowlist
    ``{description, category, priority, requestedStartDate,
    requestedCompletionDate, expectedCompletionDate, place, relatedParty,
    billingAccount}``: any other key — including ``state``, ``externalId``,
    ``productOrderItem``, ``orderRelationship``, ``id``, ``href`` and
    ``creationDate`` — is rejected with a TMF 400 naming the key, in **every**
    state (T-5).

    ``expectedCompletionDate`` (the committed date / FOC) must be a tz-aware
    RFC 3339 date-time: a bare date, a timestamp without a timezone offset or a
    malformed value is a TMF 400, and an offset timestamp is normalised to UTC
    (add-four-date-model, task 2.4).
    """

    model_config = ConfigDict(extra="forbid")

    description: str | None = None
    category: str | None = None
    priority: str | None = None
    requestedStartDate: datetime | None = None
    requestedCompletionDate: datetime | None = None
    expectedCompletionDate: AwareDatetime | None = None
    place: list[dict[str, Any]] | None = None
    relatedParty: list[dict[str, Any]] | None = None
    billingAccount: dict[str, Any] | None = None

    @field_validator("expectedCompletionDate", mode="before")
    @classmethod
    def _expected_completion_date_is_string_or_datetime(cls, value: Any) -> Any:
        if value is None or isinstance(value, (str, datetime)):
            return value
        raise ValueError("expectedCompletionDate must be an RFC 3339 date-time string")

    @field_validator("expectedCompletionDate", mode="after")
    @classmethod
    def _expected_completion_date_in_utc(
        cls, value: datetime | None
    ) -> datetime | None:
        if value is None:
            return None
        return value.astimezone(UTC)


def _required_patch_actions(body: Any) -> tuple[bool, bool]:
    """``(needs_commitment, needs_manage)`` for one merge-patch body.

    Field presence is read from the **raw** ``request.json`` keys before the
    load (ADR-0041): a JSON object carrying ``expectedCompletionDate`` needs
    ``setProductOrderCommitmentDate``; a body carrying any other patchable
    field, carrying no ``expectedCompletionDate``, or not being a JSON object
    takes the ``manageProductOrder`` path. A mixed patch needs both decisions.
    """
    if not isinstance(body, dict):
        return False, True
    if "expectedCompletionDate" in body:
        needs_manage = any(
            field in body
            for field in PATCHABLE_FIELDS
            if field != "expectedCompletionDate"
        )
        return True, needs_manage
    return False, True


def _authorize_patch(body: Any, *, resource_id: str | None) -> None:
    """The field-scoped fail-closed Cedar decisions for PATCH (ADR-0041).

    Both decisions run before the order load so an unauthorized caller learns
    nothing about order existence.
    """
    needs_commitment, needs_manage = _required_patch_actions(body)
    if needs_commitment:
        authorize(
            action=_COMMITMENT_ACTION,
            resource=_MANAGE_RESOURCE,
            resource_id=resource_id,
            vp_client=deps.get_vp_client(),
            provider=deps.get_provider(),
        )
    if needs_manage:
        authorize_command(resource_id=resource_id)


#: The patchable date fields and their typed columns (order of the event's
#: ``changedFields``).
_DATE_FIELDS: tuple[tuple[str, str], ...] = (
    ("expectedCompletionDate", "expected_completion_date"),
    ("requestedCompletionDate", "requested_completion_date"),
)


def _as_utc(value: Any) -> datetime | None:
    """Normalise a stored ISO string / datetime to a UTC instant (or None)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _changed_date_fields(
    order: dict[str, Any], body: ProductOrderUpdate, present: set[str]
) -> list[str]:
    """The date fields present in the patch whose instant actually changed."""
    changed: list[str] = []
    for field, column in _DATE_FIELDS:
        if field not in present:
            continue
        new_value: Any = getattr(body, field)
        if _as_utc(order.get(column)) != _as_utc(new_value):
            changed.append(field)
    return changed


def _recopy_inheriting_revisions(
    conn: Any, *, root_order_id: str, effective_keys: list[str]
) -> None:
    """Recopy the effective customer keys through the inheriting revision graph.

    Walks ``product_order_revision`` from ``root_order_id`` with a ``visited``
    set and no depth cap (TM-01; design › Data model §2 PATCH point). A
    revision **inherits** iff its stored ``order_payload`` carries no customer
    reference of its own (``validation.customer_party_ids(payload) == []``),
    regardless of its current row count — a zero-row revision still inherits.
    Each inheriting revision is recopied to ``effective_keys`` (``inherited =
    True``; an empty list clears its rows) and its children are visited with
    the same keys. A revision with own references is left untouched and its
    descendants are not enqueued (they follow the unchanged own-reference
    revision).
    """
    visited: set[str] = {root_order_id}
    queue: list[str] = [root_order_id]
    index = 0
    while index < len(queue):
        parent_id = queue[index]
        index += 1
        for revision_id in repository.list_revision_ids(conn, parent_id):
            if revision_id in visited:
                continue
            visited.add(revision_id)
            payload = repository.load_order_payload(conn, revision_id)
            if validation.customer_party_ids(payload or {}):
                continue
            repository.replace_order_customers(
                conn, revision_id, effective_keys, inherited=True
            )
            queue.append(revision_id)


def validation_error(exc: ValidationError) -> TmfApiError:
    """Convert a Pydantic ValidationError to a TMF 400 naming the offender.

    Public: shared by every handler module that validates a closed payload
    (CR-PO-07).
    """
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


def update_product_order(request: TmfRequest) -> TmfResponse:
    """``PATCH /productOrder/{id}`` — merge-patch (patchable fields only).

    Check order: authenticate (401, ``tmf_handler``) → ``fields=`` (400) →
    field-scoped Cedar decisions (403/503) → load (404) → state guard (409) →
    closed-payload validation (400 naming the key or the malformed date) →
    apply + audit + one ``ProductOrderAttributeValueChangeEvent`` outbox row in
    this same transaction when ``expectedCompletionDate`` or
    ``requestedCompletionDate`` actually changed (published post-commit, with
    failure absorbed). A final-state or ``held`` order is a 409 whatever the
    payload says.
    """
    fields = parse_fields(request)
    raw_order_id = path_id(request, "productOrder")
    _authorize_patch(request.json, resource_id=raw_order_id)
    order_id = str(uuid_or_404(raw_order_id))
    # add-entity-audit-trail: the audit actor (the verified caller — design
    # D8) and the request's correlation id, resolved before the transaction.
    actor = audit.actor_for(current_caller())
    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else ""

    def work(conn: Any) -> list[OutboxRow]:
        order = repository.load_order(conn, order_id)
        if order is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        # State guard: a patch is accepted only in acknowledged/inProgress.
        if order["state"] not in _PATCHABLE_STATES:
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StateConflict",
                message=(
                    f"Order in state '{order['state']}' cannot be patched; "
                    "state changes travel on the dedicated operations"
                ),
            )
        if request.json is None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="A JSON request body is required",
            )
        try:
            body = ProductOrderUpdate.model_validate(request.json)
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
        if "expectedCompletionDate" in present:
            typed["expectedCompletionDate"] = body.expectedCompletionDate
        payload: dict[str, Any] | None = None
        jsonb_present = present & {"place", "relatedParty", "billingAccount"}
        if jsonb_present:
            payload = dict(order["order_payload"])
            if "place" in present:
                payload["place"] = body.place
            if "relatedParty" in present:
                payload["relatedParty"] = body.relatedParty
            if "billingAccount" in present:
                payload["billingAccount"] = body.billingAccount
        repository.update_order_content(conn, order_id, typed=typed, payload=payload)
        # Order-customer projection maintenance (task 2.4; ADR-0049; design ›
        # Data model §2 PATCH point; TM-01): only a patch touching
        # ``relatedParty`` changes scope. The order's own rows are replaced by
        # its new customer references; a revision with none reverts to a copy
        # of the supplemented order's current rows; a plain order with none
        # has its rows cleared. Every inheriting revision of this order is
        # then recopied in this same transaction (content and projection
        # commit or roll back together — T-25).
        if "relatedParty" in present:
            new_keys = list(
                dict.fromkeys(
                    validation.customer_party_ids({"relatedParty": body.relatedParty})
                )
            )
            original_order_id = order["original_order_id"]
            if new_keys:
                repository.replace_order_customers(
                    conn, order_id, new_keys, inherited=False
                )
                effective = new_keys
            elif original_order_id is not None:
                repository.replace_order_customers(conn, order_id, [], inherited=False)
                repository.copy_order_customers(
                    conn,
                    source_order_id=original_order_id,
                    target_order_id=order_id,
                    inherited=True,
                )
                effective = repository.list_order_customers(conn, order_id)
            else:
                repository.replace_order_customers(conn, order_id, [], inherited=False)
                effective = []
            _recopy_inheriting_revisions(
                conn, root_order_id=order_id, effective_keys=effective
            )
        # add-entity-audit-trail (design › Workflows 6): the order's ``update``
        # entry — the changed-field old/new map (order-level patchable fields),
        # in this same transaction. Item fields change only through revisions
        # (the item-level ``update`` entry carries those — see the revision
        # path), so this entry is order-level only.
        old_payload = order["order_payload"]
        old_map: dict[str, Any] = {}
        new_map: dict[str, Any] = {}
        for field, column in (
            ("description", "description"),
            ("category", "category"),
            ("priority", "priority"),
        ):
            if field in present:
                old_map[field] = order[column]
                new_map[field] = typed.get(field)
        for field, column in (
            ("requestedStartDate", "requested_start_date"),
            ("requestedCompletionDate", "requested_completion_date"),
            ("expectedCompletionDate", "expected_completion_date"),
        ):
            if field in present:
                old_map[field] = order[column]  # already an ISO string
                new_value = typed.get(field)
                new_map[field] = _iso(new_value) if new_value is not None else None
        for field in ("place", "relatedParty", "billingAccount"):
            if field in present:
                old_map[field] = old_payload.get(field)
                new_map[field] = (payload or {}).get(field)
        # RC-AUD-2: an empty merge-patch (``{}`` — no patchable field present)
        # commits a no-op content update but writes NO entry: an entry with
        # empty old/new maps would be a fabricated no-change entry, the same
        # rule the m-2088 empty-diff ruling applies everywhere else. (A patch
        # that sets a field to its current value still records old==new — a
        # real change request.)
        if old_map or new_map:
            audit.write(
                conn,
                entity_type="productOrder",
                entity_id=order["external_id"] or order_id,
                action="update",
                actor=actor,
                correlation_id=correlation_id,
                order_id=order_id,
                old_values=old_map,
                new_values=new_map,
            )
        # add-four-date-model (D4): one attribute-value-change event per patch
        # that actually changed expectedCompletionDate or
        # requestedCompletionDate — in this same transaction; no event on an
        # unchanged date or a non-date patch.
        rows: list[OutboxRow] = []
        changed_dates = _changed_date_fields(order, body, present)
        if changed_dates:
            post_expected = (
                _iso(typed["expectedCompletionDate"])
                if "expectedCompletionDate" in present
                else order["expected_completion_date"]
            )
            post_requested = (
                _iso(typed["requestedCompletionDate"])
                if "requestedCompletionDate" in present
                else order["requested_completion_date"]
            )
            rows.append(
                events.write_attribute_value_change_event(
                    conn,
                    order_id=order_id,
                    expected_completion_date=post_expected,
                    requested_completion_date=post_requested,
                    changed_fields=changed_dates,
                    correlation_id=correlation_id,
                )
            )
        return rows

    rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(rows, provider=deps.get_provider())
    order = db.transaction(
        lambda conn: repository.load_order(conn, order_id),
        provider=deps.get_provider(),
    )
    if order is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(200, apply_fields_one(order_to_resource(order), fields))


def item_business(request: TmfRequest) -> TmfResponse:
    """Dispatch one ``/productOrder/{id}`` request by method."""
    method = request.method.upper()
    if method == "GET":
        return get_product_order(request)
    if method == "PATCH":
        return update_product_order(request)
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


# --------------------------------------------------------------------------
# Audit-history read surface (add-entity-audit-trail — design › Handlers)
# --------------------------------------------------------------------------
# The filter enums mirror the component's DDL CHECK vocabularies exactly (the
# shared ``galaxy_common.audit`` constants — cross-checked against the DDL in
# py-common's test_audit.py and the contract enums in the contract tests).

_AUDIT_ENTITY_TYPES: frozenset[str] = PRODUCT_ORDERING_ENTITY_TYPES
_AUDIT_ACTIONS: frozenset[str] = PRODUCT_ORDERING_ACTIONS
_AUDIT_ACTOR_TYPES: frozenset[str] = ACTOR_TYPES

#: The ``fields=`` allow-list — every attribute of the contract's AuditRecord
#: schema. An unknown attribute is a TMF 400; the selection is a post-query
#: projection and never reaches the SQL text (T-7).
_AUDIT_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "entityType",
        "entityId",
        "orderId",
        "action",
        "actorId",
        "actorType",
        "correlationId",
        "oldValues",
        "newValues",
        "context",
        "recordedAt",
    }
)

#: TMF630 identity + the schema's ``required`` attributes always present under
#: ``fields=`` selection (the projection can never produce a schema-violating
#: body — the m-0900 lesson).
_AUDIT_IDENTITY_FIELDS = (
    "id",
    "href",
    "@type",
    "entityType",
    "entityId",
    "action",
    "actorId",
    "actorType",
    "correlationId",
    "recordedAt",
)

#: The Cedar action gating the audit-history read (design › Security and IAM;
#: m-1555 item 1 / m-1662 — ``viewProductOrderData`` gates ONLY the history
#: read; order retrieval stays auth-only). Fail closed: no permit → 403, VP
#: outage → 503, zero entries disclosed on any deny.
_AUDIT_VIEW_ACTION = "viewProductOrderData"
_AUDIT_VIEW_RESOURCE = "ProductOrderAudit"

#: The contract paging bounds for the audit collection (limit capped at 1000 —
#: threat-model D-2).
_AUDIT_LIMIT_MAX = 1000


def audit_to_resource(row: dict[str, Any]) -> dict[str, Any]:
    """Map an ``audit_record`` row to the contract's ``AuditRecord`` shape
    (add-entity-audit-trail — the read-only, Galaxy-internal TMF630-style
    resource). ``orderId`` is present only when the entry carries one.

    ``href`` (RC-AUD-4, documented convention): the entry's canonical
    resource path ``/auditRecord/{id}``. The contract deliberately declares
    NO retrieve operation — the collection is the routed surface and a GET on
    the subpath answers 404 — so ``href`` names the entry's identity rather
    than a routable link (the contract examples pin this shape; pointing it
    at the collection URI instead is a contract-side decision, left to the
    contract owner)."""
    body: dict[str, Any] = {
        "id": row["id"],
        "href": f"{API_BASE_PATH}/auditRecord/{row['id']}",
        "@type": "AuditRecord",
        "entityType": row["entity_type"],
        "entityId": row["entity_id"],
        "action": row["action"],
        "actorId": row["actor_id"],
        "actorType": row["actor_type"],
        "correlationId": row["correlation_id"],
        "oldValues": row["old_values"],
        "newValues": row["new_values"],
        "context": row["context"],
        "recordedAt": row["recorded_at"],
    }
    if row.get("order_id") is not None:
        body["orderId"] = row["order_id"]
    return body


def _audit_enum_filter(
    request: TmfRequest, name: str, allowed: frozenset[str]
) -> str | None:
    """An enum query filter, validated against the contract enum (an invalid
    or empty value is a schema violation → 400)."""
    if name not in request.query:
        return None
    value = request.query[name]
    if value not in allowed:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{name} filter must be one of the {name} values",
        )
    return value


def _audit_text_filter(
    request: TmfRequest, name: str, max_len: int = 128
) -> str | None:
    """A free-text query filter, bounded by the contract's ``maxLength`` (an
    over-length value is a schema violation → 400). The value is a bound
    parameter — never interpolated into the SQL text."""
    if name not in request.query:
        return None
    value = request.query[name]
    if len(value) > max_len:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{name} exceeds the {max_len} character bound",
        )
    return value


def _audit_datetime_filter(request: TmfRequest, name: str) -> datetime | None:
    """An RFC 3339 date-time query filter (``createdFrom``/``createdTo`` — the
    inclusive bounds of ``recordedAt``). A malformed value is a schema
    violation → 400 (design › Error model)."""
    if name not in request.query:
        return None
    value = request.query[name]
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{name} must be an RFC 3339 date-time",
        ) from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _audit_paging(request: TmfRequest) -> tuple[int, int]:
    """``(offset, limit)`` for the audit collection (limit capped at 1000 —
    threat-model D-2). A schema-violating value is a TMF 400."""
    offset_raw = request.query.get("offset")
    offset = 0 if offset_raw is None else _audit_int(offset_raw, "offset")
    limit_raw = request.query.get("limit")
    limit = 50 if limit_raw is None else _audit_int(limit_raw, "limit")
    if offset < 0:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")
    if limit < 1 or limit > _AUDIT_LIMIT_MAX:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")
    return offset, limit


def _audit_int(raw: str, name: str) -> int:
    try:
        return int(raw)
    except ValueError:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{name} must be an integer",
        ) from None


def list_audit_record(request: TmfRequest) -> TmfResponse:
    """``GET /auditRecord`` — the read-only audit-history collection (orders +
    order items), ``recorded_at`` descending, filterable by ``entityId`` /
    ``entityType`` / ``action`` / ``actorId`` / ``actorType`` / ``createdFrom``
    / ``createdTo``, TMF630 paging and ``fields=`` selection.

    Validation order (design › Handlers): ``fields=`` allow-list + filter
    validation (400) → authorize (403/503, the ``viewProductOrderData`` gate,
    fail closed) → entity existence (404) → query (200). A denied caller never
    reaches the query — **zero entries disclosed** (threat-model I-2)."""
    # 1. fields= allow-list + filter validation (400) — before any decision.
    fields = parse_fields(request, _AUDIT_FIELDS)
    entity_id = _audit_text_filter(request, "entityId")
    entity_type = _audit_enum_filter(request, "entityType", _AUDIT_ENTITY_TYPES)
    action = _audit_enum_filter(request, "action", _AUDIT_ACTIONS)
    actor_id = _audit_text_filter(request, "actorId")
    actor_type = _audit_enum_filter(request, "actorType", _AUDIT_ACTOR_TYPES)
    created_from = _audit_datetime_filter(request, "createdFrom")
    created_to = _audit_datetime_filter(request, "createdTo")
    offset, limit = _audit_paging(request)
    # 2. authorize (403/503) — the viewProductOrderData gate, fail closed.
    authorize(
        action=_AUDIT_VIEW_ACTION,
        resource=_AUDIT_VIEW_RESOURCE,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    # 3. entity existence (404) — after authorization (leaks nothing).
    if entity_id is not None:
        exists = db.transaction(
            lambda conn: repository.audit_entity_exists(conn, entity_id),
            provider=deps.get_provider(),
        )
        if not exists:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"No product order or order item '{entity_id}'.",
            )
    # 4. query (200).
    total, rows = db.transaction(
        lambda conn: repository.list_audit_records(
            conn,
            entity_id=entity_id,
            entity_type=entity_type,
            action=action,
            actor_id=actor_id,
            actor_type=actor_type,
            created_from=created_from,
            created_to=created_to,
            offset=offset,
            limit=limit,
        ),
        provider=deps.get_provider(),
    )
    bodies = [audit_to_resource(row) for row in rows]
    if fields is not None:
        keep = set(_AUDIT_IDENTITY_FIELDS) | fields
        bodies = [{k: v for k, v in body.items() if k in keep} for body in bodies]
    return TmfResponse(200, bodies, headers=page_headers(total, len(bodies)))


# --------------------------------------------------------------------------
# tmf_handler wiring (auth required-by-default; per-route idempotency)
# --------------------------------------------------------------------------

list_handler = tmf_handler(
    list_product_orders,
    handler_name="productOrder.list",
    auth=auth_config(),
)

list_audit_record_handler = tmf_handler(
    list_audit_record,
    handler_name="auditRecord.list",
    auth=auth_config(),
)

item_handler = tmf_handler(
    item_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="productOrder.item",
    auth=auth_config(),
)
