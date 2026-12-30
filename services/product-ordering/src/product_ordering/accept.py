"""The shared idempotent accept handler (design §3.4, D1/D3 — task 4.3;
intake routing + agreement path — add-intake-routing-and-agreement tasks
4.2/4.3).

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

The acceptance algorithm (design §3.4 + the intake precedence
**routing → catalog → agreement**): closed-payload validation → natural key
extraction → **routing evaluation** (pure, ADR-0019 — a mis-routed order is
rejected with no catalog/agreement read; D11: the sync entry **returns** the
400 so ``@idempotent`` persists it, a re-submission with the same key replays
the original rejection) → revision guard → child hierarchy classification and
reference validation plus the **released-site gate** (one bounded
project-management release-view read — tasks 3.3/3.4) → catalog validation
(**all items, before any write** — all-or-nothing) → **on the agreement path**
the
agreement read + verification + contracted-value validation (failures
**raise** — the key is not consumed, a 503-retry creates exactly one order) →
one ``db.transaction`` (order ``acknowledged`` + items + nested item
relationships + ``product_spec_usage`` rows + revision row +
``OutboxWriter(ProductOrderCreateEvent)``; the agreement reference, the
intake path and the validation results are stored on the order and ride the
event payload — D6/D12) → post-commit hub publish (failure absorbed) → 201 +
``Location`` + the resource. A ``UniqueViolation`` on ``external_id`` rolls
back, loads the original and returns the original 201-shaped result — no
second order, no second event.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

import psycopg
from galaxy_common import (
    IdempotencySpec,
    TmfApiError,
    TmfError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.audit import ActorType
from galaxy_common.auth import current_caller
from galaxy_common.events import OutboxRow
from galaxy_common.observability import get_correlation
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from product_ordering import (
    agreement,
    audit,
    comparison,
    deps,
    domain,
    events,
    installed_base,
    orders,
    repository,
    rollup,
    routing,
    validation,
)
from product_ordering.config import API_BASE_PATH, auth_config
from product_ordering.project_client import ProjectReleaseView

__all__ = [
    "AcceptResult",
    "ItemUpdateDiff",
    "accept_async",
    "create_handler",
    "create_product_order",
    "revision_item_diffs",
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

#: The child-order link (fixed literal, bound parameters): records the roll-up
#: key (``parent_order_id``), the server-assigned ``order_classification`` and
#: the referenced project's external id (``project_external_id`` — typed text,
#: never an FK) on the accepted child order, in the acceptance transaction. A
#: child-order revision is excluded from the roll-up by its classification.
_LINK_CHILD_ORDER = (
    "UPDATE product_order SET parent_order_id = %s, "
    "order_classification = %s, project_external_id = %s WHERE id = %s"
)
#: The server-assigned classification on an accepted order that is not a
#: child (``umbrella`` / ``transactional`` / a ``*Revision``), fixed literal
#: with the value as a bound parameter.
_SET_ORDER_CLASSIFICATION = (
    "UPDATE product_order SET order_classification = %s WHERE id = %s"
)
#: The referenced parent order's local snapshot (one parameterized row read) —
#: state, classification, hierarchy fields and payload for the child reference
#: validation (design › Workflows › child-order intake step 3).
_SELECT_PARENT_ORDER = (
    "SELECT state, order_classification, parent_order_id, intake_path, "
    "agreement_reference_id, order_payload FROM product_order WHERE id = %s"
)
#: The supplemented order's hierarchy fields (revision classification —
#: contract › OrderClassification; one parameterized row read in the revision
#: guard's transaction).
_SELECT_ORDER_HIERARCHY = (
    "SELECT order_classification, parent_order_id, intake_path, "
    "agreement_reference_id FROM product_order WHERE id = %s"
)


def _rows_of(result: Any) -> list[tuple[Any, ...]]:
    fetchall = getattr(result, "fetchall", None)
    if callable(fetchall):
        return [tuple(row) for row in fetchall()]
    if result is None:
        return []
    if isinstance(result, (list, tuple)):
        return [tuple(row) for row in result]
    return []


def _optional_str(value: Any) -> str | None:
    return str(value) if value is not None else None


def _canonical_parent_order_id(raw_id: str) -> str:
    """The parent id as a UUID query value, or `400 InvalidReference` (a
    malformed id can never address an order — never a 500)."""
    try:
        return str(uuid.UUID(raw_id))
    except (ValueError, AttributeError, TypeError):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidReference",
            message=f"parentOrderReference '{raw_id}' does not exist",
        ) from None


def _load_parent_order(conn: Any, parent_id: str) -> validation.ParentOrder | None:
    """Load the referenced parent's local snapshot, or None when unknown."""
    rows = _rows_of(conn.execute(_SELECT_PARENT_ORDER, (parent_id,)))
    if not rows:
        return None
    row = rows[0]
    payload = row[5] if isinstance(row[5], Mapping) else {}
    return validation.ParentOrder(
        id=parent_id,
        state=str(row[0]),
        order_classification=_optional_str(row[1]),
        parent_order_id=_optional_str(row[2]),
        intake_path=_optional_str(row[3]),
        agreement_reference_id=_optional_str(row[4]),
        order_payload=payload,
    )


# --------------------------------------------------------------------------
# Revision classification, child-revision inheritance and the umbrella-
# revision ordered-scope comparison (design › Workflows › umbrella-revision
# path check — task 3.5; threat-model E3)
# --------------------------------------------------------------------------


def _same_reference_id(left: str, right: str) -> bool:
    """Whether two reference ids address the same resource (UUIDs compare by
    canonical form; opaque ids like agreements compare literally)."""
    if left == right:
        return True
    try:
        return str(uuid.UUID(left)) == str(uuid.UUID(right))
    except (ValueError, AttributeError, TypeError):
        return False


def _payload_reference(
    payload: Mapping[str, Any], key: str
) -> Mapping[str, Any] | None:
    value = payload.get(key)
    return value if isinstance(value, Mapping) else None


def _reference_id(payload: Mapping[str, Any], key: str) -> str | None:
    reference = _payload_reference(payload, key)
    if reference is not None:
        identifier = reference.get("id")
        if isinstance(identifier, str) and identifier:
            return identifier
    return None


def _inherited_reference(
    payload: Mapping[str, Any],
    key: str,
    *,
    id_value: str,
    default_href: str | None = None,
    default_type: str | None = None,
) -> dict[str, Any]:
    """The reference dict inherited from the supplemented order's payload
    (its href / @type when carried, else the standard default)."""
    reference = _payload_reference(payload, key) or {}
    inherited: dict[str, Any] = {"id": id_value}
    href = reference.get("href")
    if not isinstance(href, str) and default_href is not None:
        href = default_href
    if isinstance(href, str):
        inherited["href"] = href
    ref_type = reference.get("@type")
    if not isinstance(ref_type, str) and default_type is not None:
        ref_type = default_type
    if isinstance(ref_type, str):
        inherited["@type"] = ref_type
    return inherited


def _reference_mismatch(field: str, given: str, original: str | None) -> TmfApiError:
    """The 400 InvalidReference of a child-order revision naming a different
    parent, agreement or project reference (spec › Revisions keep the
    classification of the order they supplement)."""
    return TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="InvalidReference",
        message=(
            f"{field} '{given}' differs from the original child order's "
            f"reference '{original or 'none'}'; a child-order revision "
            "inherits the original child's parent-order, agreement and project "
            "references"
        ),
    )


def _apply_child_revision_inheritance(
    *,
    body: ProductOrderCreate,
    original_order: Mapping[str, Any],
    original_parent_order_id: str | None,
    original_agreement_reference_id: str | None,
    original_payload: Mapping[str, Any],
) -> None:
    """Resolve a child-order revision's references: inherit the original
    child's parent-order, agreement and project references when the revision
    names none, and reject a different parent, agreement or project with a
    ``400 InvalidReference`` naming the reference (task 3.5).

    The resolved references are placed on the parsed body so the accepted
    revision's resource, its create event and the stored typed columns carry
    them — no project-management call is made for a child revision.
    """
    parent_target = (
        original_parent_order_id
        or _optional_str(original_order.get("parent_order_id"))
        or _reference_id(original_payload, "parentOrderReference")
    )
    project_target = _optional_str(original_order.get("project_external_id")) or (
        _reference_id(original_payload, "projectReference")
    )
    agreement_target = (
        original_agreement_reference_id
        or _optional_str(original_order.get("agreement_reference_id"))
        or _reference_id(original_payload, "agreementReference")
    )

    if body.parentOrderReference is not None:
        if parent_target is None or not _same_reference_id(
            body.parentOrderReference.id, parent_target
        ):
            raise _reference_mismatch(
                "parentOrderReference", body.parentOrderReference.id, parent_target
            )
    elif parent_target is not None:
        body.parentOrderReference = ParentOrderReferenceCreate.model_validate(
            _inherited_reference(
                original_payload,
                "parentOrderReference",
                id_value=parent_target,
                default_href=f"{API_BASE_PATH}/productOrder/{parent_target}",
                default_type="ProductOrderRef",
            )
        )

    if body.projectReference is not None:
        if project_target is None or not _same_reference_id(
            body.projectReference.id, project_target
        ):
            raise _reference_mismatch(
                "projectReference", body.projectReference.id, project_target
            )
    elif project_target is not None:
        body.projectReference = ProjectReferenceCreate.model_validate(
            _inherited_reference(
                original_payload,
                "projectReference",
                id_value=project_target,
                default_href=(
                    f"/tmf-api/projectManagement/v5/customerProject/{project_target}"
                ),
                default_type="CustomerProjectRef",
            )
        )

    stored_agreement_href = _optional_str(
        original_order.get("agreement_reference_href")
    )
    if body.agreementReference is not None:
        if agreement_target is None or not _same_reference_id(
            body.agreementReference.id, agreement_target
        ):
            raise _reference_mismatch(
                "agreementReference", body.agreementReference.id, agreement_target
            )
    elif agreement_target is not None:
        body.agreementReference = AgreementReferenceCreate.model_validate(
            _inherited_reference(
                original_payload,
                "agreementReference",
                id_value=agreement_target,
                default_href=stored_agreement_href,
                default_type="AgreementRef",
            )
        )


def _original_items_for_digest(
    items: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Normalize stored ``product_order_item`` rows to the API item shape the
    shared ``comparison.order_item_digest`` consumes."""
    normalized: list[dict[str, Any]] = []
    for row in items:
        if not isinstance(row, Mapping):
            continue
        payload = row.get("item_payload")
        payload_map = payload if isinstance(payload, Mapping) else {}
        product = payload_map.get("product")
        product_map = product if isinstance(product, Mapping) else {}
        specification = product_map.get("productSpecification")
        specification_map = specification if isinstance(specification, Mapping) else {}
        spec_id = row.get("product_specification_id") or specification_map.get("id")
        spec_version = row.get("product_specification_version")
        if spec_version is None:
            spec_version = specification_map.get("version")
        characteristics = product_map.get("productCharacteristic")
        normalized.append(
            {
                "id": row.get("item_key"),
                "action": row.get("action"),
                "quantity": row.get("quantity"),
                "product": {
                    "productSpecification": {
                        "id": spec_id,
                        "version": spec_version,
                    },
                    "productCharacteristic": (
                        characteristics if isinstance(characteristics, list) else []
                    ),
                },
            }
        )
    return normalized


def _revision_items_for_digest(items: Sequence[ItemCreate]) -> list[dict[str, Any]]:
    """Normalize the revision's closed ``ItemCreate`` payload items to the API
    item shape the shared ``comparison.order_item_digest`` consumes."""
    return [
        {
            "id": item.id,
            "action": item.action,
            "quantity": item.quantity,
            "product": {
                "productSpecification": {
                    "id": item.product.productSpecification.id,
                    "version": item.product.productSpecification.version,
                },
                "productCharacteristic": [
                    {"name": characteristic.name, "value": characteristic.value}
                    for characteristic in (item.product.productCharacteristic or [])
                ],
            },
        }
        for item in items
    ]


def _umbrella_revision_changed_sites(
    original_order: Mapping[str, Any],
    body: ProductOrderCreate,
    body_dict: Mapping[str, Any],
) -> list[str]:
    """The sites whose ordered scope the umbrella revision changes (design ›
    Workflows › umbrella-revision path check).

    The order-level item digest applies to every site the order covers (items
    are not site-bound in TMF622), and a site's place membership change adds
    or removes that site. Returns the changed-scope site codes sorted (the
    first offending site is named).
    """
    original_payload = original_order.get("order_payload")
    payload_map = original_payload if isinstance(original_payload, Mapping) else {}
    original_places = comparison.place_code_set(payload_map.get("place"))
    # An omitted place inherits the original's sites (a revision that does not
    # touch places — e.g. a date-only revision — changes no site membership);
    # an explicit list (including empty) is compared as submitted.
    revision_places_raw = body_dict.get("place")
    revision_places = (
        original_places
        if revision_places_raw is None
        else comparison.place_code_set(revision_places_raw)
    )
    original_items = _original_items_for_digest(original_order.get("items") or [])
    revision_items = _revision_items_for_digest(body.productOrderItem)
    digest_changed = comparison.order_item_digest(
        original_items
    ) != comparison.order_item_digest(revision_items)
    if digest_changed:
        return sorted(original_places | revision_places)
    if original_places != revision_places:
        return sorted(original_places ^ revision_places)
    return []


def _validate_umbrella_revision_sites(
    *, changed_sites: Sequence[str], view: ProjectReleaseView
) -> None:
    """The umbrella-revision path check over the changed-scope sites (design ›
    Workflows › umbrella-revision path check; spec › Revisions follow the site
    release lifecycle path).

    ``unreleased`` ⇒ accepted in place; a brand-new place that is not yet a
    project site has no release state and is treated as unreleased (review-focus
    item 4); ``released`` (not live) ⇒ ``409 SiteChangePathRequired`` naming
    the site, its state and ``inFlightChange``; live (``changeOrder``) ⇒ ``409``
    naming ``changeOrder``. The sites are checked in sorted site-code order, so
    the first offending site is named.
    """
    sites = {site.siteCode: site for site in view.sites}
    for code in sorted(changed_sites):
        site = sites.get(code)
        if site is None:
            # A brand-new place not yet a project site: no release state yet —
            # treated as unreleased scope, accepted in place.
            continue
        if site.releaseState != "released":
            continue  # unreleased ⇒ accepted in place
        path = "changeOrder" if site.changePath == "changeOrder" else "inFlightChange"
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="SiteChangePathRequired",
            message=(
                f"Site '{code}' is '{site.releaseState}'; changing its ordered "
                f"scope requires the '{path}' path"
            ),
        )


def _check_umbrella_revision_path(
    *,
    original_order_id: str,
    original_order: Mapping[str, Any],
    body: ProductOrderCreate,
    body_dict: Mapping[str, Any],
    correlation_id: str,
) -> None:
    """The umbrella-revision path check (only umbrella-order revisions read
    site release state — child and transactional revisions make no
    project-management call; F-01/F-02).

    The supplemented umbrella order's project is resolved authoritatively by
    project-management from the order-feed link through the order-scoped
    release view (``GET /order/{orderId}/releaseView`` with the supplemented
    umbrella order id). There is no fallback to a stored umbrella project link
    or a linked child's project. A supplied ``projectReference`` is validated
    against the linked project and the umbrella's customer (a consistency
    check only, never a selector); a revision that neither changes a site's
    scope nor supplies ``projectReference`` makes no project-management call.
    """
    changed_sites = _umbrella_revision_changed_sites(original_order, body, body_dict)
    supplied_project = (
        body.projectReference.id if body.projectReference is not None else None
    )
    original_payload = original_order.get("order_payload")
    umbrella_order = original_payload if isinstance(original_payload, Mapping) else {}
    if not changed_sites and supplied_project is None:
        # No ordered-scope change and no supplied reference (e.g. date-only):
        # no project-management read, but the cross-tenant customer guard still
        # applies (SEC-6).
        validation.validate_umbrella_revision_customer(
            umbrella_order_id=original_order_id,
            umbrella_order=umbrella_order,
            revision_order=body_dict,
        )
        return
    view = validation.read_order_project_release_view(
        original_order_id, correlation_id=correlation_id
    )
    validation.validate_umbrella_revision_linkage(
        umbrella_order_id=original_order_id,
        umbrella_order=umbrella_order,
        revision_order=body_dict,
        revision_project_reference=supplied_project,
        view=view,
    )
    if changed_sites:
        _validate_umbrella_revision_sites(changed_sites=changed_sites, view=view)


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
    """An order item on a create payload (contract › ProductOrderItemCreate).

    ``installedBaseReference`` is the Galaxy extension required on every
    ``modify``/``delete`` (lifecycle) item — declared optional here with the
    conditional rule enforced at intake (the ``agreementReference``
    precedent; contract › ProductOrderItemCreate)."""

    id: str = Field(min_length=1)
    action: Literal["add", "modify", "delete", "noChange"]
    quantity: int | None = Field(default=None, ge=1)
    product: ProductCreate
    productOrderItemRelationship: list[OrderItemRelationshipCreate] | None = None
    installedBaseReference: InstalledBaseReferenceCreate | None = None


class OrderRelationshipCreate(BaseModel):
    """An order relationship on a create payload — only ``supplements`` is
    accepted (the revision mechanism; contract › OrderRelationshipCreate)."""

    id: str = Field(min_length=1)
    relationshipType: Literal["supplements"]


class AgreementReferenceCreate(BaseModel):
    """The TMF651 Agreement reference on a create payload (contract ›
    AgreementReference — the Galaxy extension; TMF622 v5 has no native
    agreement field). Closed: ``{id, href, @type}``."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    href: str | None = None
    type: str | None = Field(default=None, alias="@type")


class ParentOrderReferenceCreate(BaseModel):
    """The umbrella (parent) order reference on a child-order payload
    (contract › ParentOrderReference — the Galaxy extension). Closed:
    ``{id, href, @type}``."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    href: str | None = None
    type: str | None = Field(default=None, alias="@type")


class ProjectReferenceCreate(BaseModel):
    """The customer project reference on a child-order payload (contract ›
    ProjectReference — the Galaxy extension). Closed: ``{id, href, @type}``."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    href: str | None = None
    type: str | None = Field(default=None, alias="@type")


class InstalledBaseReferenceCreate(BaseModel):
    """The installed-base reference a caller declares on a lifecycle order
    item (contract › InstalledBaseReferenceCreate — the Galaxy extension).
    Closed: ``{id, inventoryType}``."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    inventoryType: Literal["product", "service", "resource"]


class ProductOrderCreate(BaseModel):
    """The closed create payload (contract › ProductOrderCreate).

    ``extra="forbid"`` mirrors the contract's ``additionalProperties: false``:
    any key outside the allowlist — including ``state``, ``id``, ``href``,
    ``creationDate``, ``intakePath`` and ``contractedValueValidation`` (the
    server-assigned fields — T-7) — is rejected with a TMF 400 naming the key
    (T-6). An accepted order always starts in state ``acknowledged``.
    ``agreementReference`` is accepted (create-only; not patchable).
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
    agreementReference: AgreementReferenceCreate | None = None
    parentOrderReference: ParentOrderReferenceCreate | None = None
    projectReference: ProjectReferenceCreate | None = None


# --------------------------------------------------------------------------
# Per-item revision diff (add-entity-audit-trail — design › Workflows 6,
# m-2088 ruling: implement exactly)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ItemUpdateDiff:
    """One modified item of a revision: the **changed keys only** and their
    old/new values. An empty diff produces no :class:`ItemUpdateDiff` at all —
    no fabricated changes (the D6 ``revisionUntouched`` philosophy)."""

    item_key: str
    old_values: dict[str, Any]
    new_values: dict[str, Any]


def _row_item_values(item: dict[str, Any]) -> dict[str, Any]:
    """The **old** map of a stored item row (m-2088): the typed
    ``action`` / ``quantity`` / ``product_specification_id`` + each
    ``productCharacteristic`` of ``item_payload``, keyed by characteristic
    name. A characteristic whose name equals a typed field name shadows that
    typed key (deterministic; showcase data does not collide)."""
    values: dict[str, Any] = {
        "action": item["action"],
        "quantity": item["quantity"],
        "product_specification_id": item["product_specification_id"],
    }
    payload = item.get("item_payload")
    product = payload.get("product") if isinstance(payload, dict) else None
    if isinstance(product, dict):
        for characteristic in product.get("productCharacteristic") or []:
            if isinstance(characteristic, dict) and isinstance(
                characteristic.get("name"), str
            ):
                values[characteristic["name"]] = characteristic.get("value")
    return values


def _create_item_values(item: ItemCreate) -> dict[str, Any]:
    """The **new** map of a revision ``ItemCreate`` — the same keys as
    :func:`_row_item_values` (m-2088), including the same shadowing rule."""
    values: dict[str, Any] = {
        "action": item.action,
        "quantity": item.quantity,
        "product_specification_id": item.product.productSpecification.id,
    }
    for characteristic in item.product.productCharacteristic or []:
        values[characteristic.name] = characteristic.value
    return values


def revision_item_diffs(
    original_items: list[dict[str, Any]], revision_items: list[ItemCreate]
) -> list[ItemUpdateDiff]:
    """The per-item ``update`` diffs of one revision (design › Workflows 6,
    m-2088 ruling — pinned, implement exactly).

    For each revision item whose ``id`` matches an original-order ``item_key``
    (the original rows are loaded in the same transaction): old map =
    :func:`_row_item_values`, new map = :func:`_create_item_values`; every
    changed key yields one old/new pair. An **empty diff yields no diff** (no
    fabricated changes). Items whose key matches no original item are
    **added** items — no diff here: the generic acceptance hook's per-item
    ``create`` already records them (entity = ``item_key``, ``order_id`` =
    the revision order's uuid)."""
    originals = {str(item["item_key"]): item for item in original_items}
    diffs: list[ItemUpdateDiff] = []
    for item in revision_items:
        original = originals.get(item.id)
        if original is None:
            continue  # an added item — the generic create hook covers it
        old = _row_item_values(original)
        new = _create_item_values(item)
        changed_keys = [
            key for key in old.keys() | new.keys() if old.get(key) != new.get(key)
        ]
        if changed_keys:
            diffs.append(
                ItemUpdateDiff(
                    item_key=item.id,
                    old_values={key: old.get(key) for key in changed_keys},
                    new_values={key: new.get(key) for key in changed_keys},
                )
            )
    return diffs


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


def _record_intake_rejection(
    external_id: str | None,
    reason_code: str,
    *,
    actor: tuple[str, ActorType],
    correlation_id: str,
) -> None:
    """Write ONE ``reject`` audit entry for an intake rejection (add-entity-
    audit-trail, design › Workflows 6 item 6; RC-AUD-1 ruling, m-2139).

    A rejected order is **never stored** (the delivered behavior: nothing is
    written on a 400), so the entry cannot ride a state-change transaction —
    it rides its **own short transaction inside the idempotent handler body**.

    **Once-only comes from a conditional-INSERT fold, NOT the idempotency
    store** (RC-AUD-1): the idempotency layer deliberately deletes its record
    on any raised error (ICA-03 — a 4xx/5xx must not poison the key, so a
    client can fix and resubmit), so a same-key replay of a **rejected**
    submission re-enters this handler and would rewrite the entry. The
    ``reject`` INSERT is therefore conditional on its natural key
    ``(entity_id, action='reject', context->>'reasonCode')``
    (:func:`product_ordering.audit.write_reject`): a replay of the same
    submission (same payload → same ``reasonCode``) folds into the first
    entry; a genuinely different rejection (different ``reasonCode``) is
    still recorded. ``correlation_id`` is deliberately NOT part of the fold
    key (a replay carries a new one). Concurrency is covered by DSQL
    serializable isolation + the OCC retry. Both call sites (the exception
    path and the routing-rejection return path) share this fold — on the
    routing path the 400 IS stored, so the fold is a no-op there.

    The entity is the order's ``externalId`` (the only identifier a rejected
    order ever has); ``order_id`` is NULL (never stored). A keyless order (no
    ``externalId``) has no stable entity handle — no entry (documented edge).
    **503s are NOT rejections** (retryable, nothing stored, no entry) — the
    caller only invokes this for 400 outcomes."""
    if external_id is None:
        return

    def work(conn: Any) -> None:
        audit.write_reject(
            conn,
            entity_id=external_id,
            actor=actor,
            correlation_id=correlation_id,
            reason_code=reason_code,
        )

    db.transaction(work, provider=deps.get_provider())


def _routing_rejection(
    *,
    body: ProductOrderCreate,
    body_dict: Mapping[str, Any],
    external_id: str | None,
    actor: tuple[str, ActorType],
    correlation_id: str,
) -> AcceptResult | None:
    """Evaluate intake routing over the submission and return the routing
    rejection when it requires the agreement path without an
    ``agreementReference`` (ADR-0019; the delivered routing precedence).

    The submission is routed on its **effective** payload: for a revision this
    runs after the revision guard and reference inheritance, so an inherited
    agreement reference places the revision on the agreement path (F-03). A
    mis-routed SYNC submission RETURNS the 400 so Powertools ``@idempotent``
    persists it (D11); the async entry logs + acks (permanent).
    """
    rule_rows = db.transaction(
        lambda conn: repository.list_active_routing_rules(conn),
        provider=deps.get_provider(),
    )
    decision = routing.evaluate(
        [
            routing.RoutingRule(
                id=row["id"],
                name=row["name"],
                condition=tuple(row["condition"]),
                target_path=row["target_path"],
            )
            for row in rule_rows
        ],
        body_dict,
    )
    if decision.required_path == "agreement" and body.agreementReference is None:
        fired = decision.fired_rule
        assert fired is not None  # an agreement-path decision always fired a rule
        message = (
            "Order requires the agreement path: routing rule "
            f"'{fired.name}' fired ({routing.describe_match(fired, body_dict)}) "
            "but the order carries no agreementReference"
        )
        error_body = TmfError(
            code="400",
            reason="IntakeRoutingRejected",
            message=message,
            status="400",
        ).to_tmf_dict()
        # add-entity-audit-trail: the routing rejection is a 400 intake
        # rejection — ONE ``reject`` entry (entity = the order's externalId,
        # context {reasonCode}) in its own short transaction (the order is
        # never stored). This path RETURNS the 400, so the idempotency store
        # answers a same-key replay without re-entering; the shared fold
        # (RC-AUD-1) is a no-op here.
        _record_intake_rejection(
            external_id,
            "IntakeRoutingRejected",
            actor=actor,
            correlation_id=correlation_id,
        )
        return AcceptResult(
            response=TmfResponse(400, error_body),
            outcome="routing-rejected",
            order_id="",
        )
    return None


def _accept(
    body_dict: dict[str, Any],
    *,
    external_id_attribute: str | None,
    correlation_id: str,
    actor: tuple[str, ActorType],
    submission_key: str | None = None,
) -> AcceptResult:
    """The shared accept core with the **intake-rejection audit hook** (add-
    entity-audit-trail, design › Workflows 6, m-1555 item 2).

    A 400 intake rejection (catalog / installed-base / agreement / contracted-
    value) writes ONE ``reject`` entry in its own short transaction before the
    error propagates — a rejected order is never stored, so the entry cannot
    ride a state-change transaction. Once-only on this path is NOT the
    idempotency store (its record is deleted on exception, ICA-03 — a replay
    re-enters): the ``reject`` entry's own conditional-INSERT fold on
    ``(entity_id, reasonCode)`` is what keeps it once-only (RC-AUD-1 ruling,
    m-2139; see :func:`_record_intake_rejection`). **503s (catalog/agreement
    unavailable) are NOT rejections** — retryable, nothing stored, no entry
    (only ``VALIDATION``-kind errors are recorded)."""
    try:
        return _accept_core(
            body_dict,
            external_id_attribute=external_id_attribute,
            correlation_id=correlation_id,
            actor=actor,
            submission_key=submission_key,
        )
    except TmfApiError as exc:
        if exc.kind is TmfErrorKind.VALIDATION:
            # The authoritative externalId: the async attribute when present,
            # else the body's natural key (the reject entry's entity handle).
            external_id = external_id_attribute
            if external_id is None and isinstance(body_dict, dict):
                external_id = domain.extract_external_id(body_dict.get("externalId"))
            _record_intake_rejection(
                external_id,
                exc.reason or "InvalidInput",
                actor=actor,
                correlation_id=correlation_id,
            )
        raise


def _accept_core(
    body_dict: dict[str, Any],
    *,
    external_id_attribute: str | None,
    correlation_id: str,
    actor: tuple[str, ActorType],
    submission_key: str | None = None,
) -> AcceptResult:
    """Steps 1–9 of the acceptance algorithm (design §3.4 + the intake
    precedence routing → catalog → agreement).

    ``actor`` is the audit actor of this submission — the **verified** caller
    on the sync entry, the configured async intake system on the async entry
    (design D8, threat-model T-5/S-1). It names the ``create`` and ``reject``
    audit entries."""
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
        raise orders.validation_error(exc) from exc

    # 2. Natural key extraction (+ the async attribute rules — TM-PO-02).
    external_id = domain.extract_external_id(body.externalId)
    if external_id_attribute is not None:
        external_id = domain.require_external_id_attribute(
            external_id_attribute, external_id
        )

    # 3. Routing evaluation (pure, ADR-0019 — routing runs FIRST for a new
    #    order: a mis-routed order is rejected with no catalog/agreement read).
    #    A revision is routed on its effective payload **after** the revision
    #    guard and reference inheritance (step 4b), so an inherited agreement
    #    reference places it on the agreement path (F-03).
    is_revision = bool(body.orderRelationship)
    if not is_revision:
        routing_rejection = _routing_rejection(
            body=body,
            body_dict=body_dict,
            external_id=external_id,
            actor=actor,
            correlation_id=correlation_id,
        )
        if routing_rejection is not None:
            return routing_rejection

    # 4. Revision guard (supplements only; unknown → 404, final → 409) and the
    #    supplemented order's hierarchy fields (revision classification —
    #    contract › OrderClassification: a revision keeps the family of the
    #    order it supplements).
    original_order_id: str | None = None
    original_order: dict[str, Any] | None = None
    original_classification: str | None = None
    original_parent_order_id: str | None = None
    original_intake_path: str | None = None
    original_agreement_reference_id: str | None = None
    original_payload: Mapping[str, Any] = {}
    for relationship in body.orderRelationship or []:
        try:
            resolved_original = str(uuid.UUID(relationship.id))
        except ValueError as exc:
            raise TmfApiError(TmfErrorKind.NOT_FOUND) from exc

        def load_original(
            conn: Any, oid: str = resolved_original
        ) -> tuple[dict[str, Any] | None, tuple[Any, ...] | None]:
            original = repository.load_order(conn, oid)
            if original is None:
                return None, None
            rows = _rows_of(conn.execute(_SELECT_ORDER_HIERARCHY, (oid,)))
            return original, rows[0] if rows else None

        original, hierarchy = db.transaction(
            load_original, provider=deps.get_provider()
        )
        if original is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        domain.validate_revision_target(str(original["state"]))
        original_order_id = resolved_original
        original_order = original
        if hierarchy is not None:
            original_classification = _optional_str(hierarchy[0])
            original_parent_order_id = _optional_str(hierarchy[1])
            original_intake_path = _optional_str(hierarchy[2])
            original_agreement_reference_id = _optional_str(hierarchy[3])
        else:
            original_intake_path = _optional_str(original.get("intake_path"))
            original_agreement_reference_id = _optional_str(
                original.get("agreement_reference_id")
            )
        payload = original.get("order_payload")
        original_payload = payload if isinstance(payload, Mapping) else {}

    # 4b. Classify (pure, no I/O — design › Workflows › child-order intake
    #     step 2) and validate the hierarchy references of a child order (step
    #     3 — local reads + one bounded project-management read, ADR-0045),
    #     the child-order revision reference inheritance and the
    #     umbrella-revision path check (task 3.5). The intake path is agreement
    #     iff the order carries an agreement reference (delivered D14). A
    #     missing/invalid reference rejects with the TMF
    #     InvalidReference/ParentRollupFinal/SiteChangePathRequired shape before
    #     any catalog, agreement or PM side effect.
    intake_path = (
        "agreement" if body.agreementReference is not None else "transactional"
    )
    order_classification = routing.classify_order(
        is_revision=original_order_id is not None,
        intake_path=intake_path,
        has_parent_reference=body.parentOrderReference is not None,
        has_project_reference=body.projectReference is not None,
        original_classification=original_classification,
        original_parent_order_id=original_parent_order_id,
        original_intake_path=original_intake_path,
        original_agreement_reference_id=original_agreement_reference_id,
        original_payload=original_payload,
    )
    parent_id: str | None = None
    if order_classification == "child":
        validation.require_child_reference_presence(
            has_parent=body.parentOrderReference is not None,
            has_project=body.projectReference is not None,
            has_agreement=body.agreementReference is not None,
        )
        assert body.parentOrderReference is not None
        assert body.projectReference is not None
        assert body.agreementReference is not None
        parent_id = _canonical_parent_order_id(body.parentOrderReference.id)
        parent = db.transaction(
            lambda conn: _load_parent_order(conn, parent_id),
            provider=deps.get_provider(),
        )
        validation.validate_parent_reference(
            parent_id=body.parentOrderReference.id,
            parent=parent,
            child_order=body_dict,
            child_agreement_id=body.agreementReference.id,
        )
        project_view = validation.read_project_release_view(
            body.projectReference.id, correlation_id=correlation_id
        )
        validation.validate_child_project(
            project_id=body.projectReference.id,
            view=project_view,
            child_order=body_dict,
        )
        # Step 4 — released-site gate on the same bounded PM read (task 3.4):
        # every place is a site of the project in release state `released`.
        validation.validate_child_sites(
            project_id=body.projectReference.id,
            view=project_view,
            child_order=body_dict,
        )
    elif order_classification == "childRevision":
        # A child-order revision inherits the original child's parent-order,
        # agreement and project references (a different reference is a 400
        # naming it) and makes no project-management call (task 3.5). Its
        # customer party ids MUST be present and intersect the supplemented
        # child order's (cross-tenant guard, SEC-5 / threat-model TM-01).
        assert original_order is not None
        assert original_order_id is not None
        validation.validate_child_revision_customer(
            child_order_id=original_order_id,
            child_order=original_payload,
            revision_order=body_dict,
        )
        _apply_child_revision_inheritance(
            body=body,
            original_order=original_order,
            original_parent_order_id=original_parent_order_id,
            original_agreement_reference_id=original_agreement_reference_id,
            original_payload=original_payload,
        )
        intake_path = (
            "agreement" if body.agreementReference is not None else "transactional"
        )
    elif order_classification == "umbrellaRevision":
        # Only umbrella-order revisions read site release state (task 3.5).
        assert original_order_id is not None
        assert original_order is not None
        _check_umbrella_revision_path(
            original_order_id=original_order_id,
            original_order=original_order,
            body=body,
            body_dict=body_dict,
            correlation_id=correlation_id,
        )

    # 4c. Routing evaluation for a revision on the effective payload (after the
    #     revision guard, classification and reference inheritance): a routing
    #     rule firing on the revision's items must not reject an inherited
    #     agreement reference (F-03).
    if is_revision:
        routing_rejection = _routing_rejection(
            body=body,
            body_dict=body_dict,
            external_id=external_id,
            actor=actor,
            correlation_id=correlation_id,
        )
        if routing_rejection is not None:
            return routing_rejection

    # 5. Catalog validation — all items, BEFORE any write (all-or-nothing).
    # Fetch the distinct referenced versions concurrently (independent catalog
    # reads), then validate items in payload order so the first failing item
    # still yields the same deterministic error.
    catalog = deps.get_catalog_client()
    raw_items = body_dict.get("productOrderItem") or []
    distinct_versions = list(
        dict.fromkeys(
            item.product.productSpecification.id for item in body.productOrderItem
        )
    )

    def fetch_version(version_id: str) -> tuple[str, Any]:
        try:
            return version_id, catalog.get_version(version_id)
        except TmfApiError as exc:
            return version_id, exc

    if len(distinct_versions) > 1:
        with ThreadPoolExecutor(max_workers=min(4, len(distinct_versions))) as pool:
            fetched_versions = dict(pool.map(fetch_version, distinct_versions))
    else:
        fetched_versions = dict(fetch_version(vid) for vid in distinct_versions)

    for index, item in enumerate(body.productOrderItem):
        label = f"productOrderItem[{index}]"
        spec_ref = item.product.productSpecification
        version_result = fetched_versions[spec_ref.id]
        if isinstance(version_result, TmfApiError):
            if version_result.kind is TmfErrorKind.VALIDATION:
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
            raise version_result
        version = version_result
        domain.validate_item_version(
            item_label=label,
            spec_ref={"id": spec_ref.id, "version": spec_ref.version},
            version={
                "id": version.id,
                "version": version.version,
                "lifecycle_status": version.lifecycle_status,
            },
            # The item's already-validated closed TMF622 action (the
            # action-aware version-state rule — the retired acceptance is for
            # lifecycle actions only; ItemCreate.action, threat-model TM-2).
            action=item.action,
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
    # against the item set below; the type enum here). A duplicate
    # (item, related item, type) triple inside the payload is rejected here —
    # before any write — with a 400 naming the offender (CR-PO-01), mirroring
    # the standalone endpoint's duplicate rule.
    seen_relationships: set[tuple[str, str, str]] = set()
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
            triple = (item.id, item_rel.id, item_rel.relationshipType)
            if triple in seen_relationships:
                raise TmfApiError(
                    TmfErrorKind.VALIDATION,
                    reason="InvalidInput",
                    message=(
                        f"productOrderItem[{index}] duplicates item relationship: "
                        f"item '{item.id}' relates to item '{item_rel.id}' with "
                        f"type '{item_rel.relationshipType}' more than once"
                    ),
                )
            seen_relationships.add(triple)

    # 5b. Lifecycle installed-base validation (add-installed-base-read-and-
    # adopt design D4 — the pipeline position routing → catalog → **lifecycle
    # installed-base** → agreement → transaction). It runs only when the order
    # has ≥ 1 item with ``action: modify | delete`` (``add``/``noChange``-only
    # orders skip it entirely — no extra hop). Per lifecycle item, sequential
    # — the first failure rejects the whole order: **no order is created** and
    # the ``Idempotency-Key`` is **not consumed** (the delivered failed-command
    # behavior — a same-key re-submission replays the original 400 or retries
    # cleanly after a 503).
    validated_references: dict[str, tuple[str, str, str | None, str | None]] = {}
    lifecycle_items = [
        (index, item)
        for index, item in enumerate(body.productOrderItem)
        if item.action in installed_base.LIFECYCLE_ACTIONS
    ]
    if lifecycle_items:
        client = deps.get_installed_base_client()
        for index, item in lifecycle_items:
            label = f"productOrderItem[{index}]"
            reference = item.installedBaseReference
            if reference is None:
                # Missing reference — no read needed (intake-boundary
                # validation).
                raise TmfApiError(
                    TmfErrorKind.VALIDATION,
                    reason="InstalledBaseValidationFailed",
                    message=(
                        f"{label} (action '{item.action}') references no "
                        "installed-base entry; a lifecycle item MUST carry an "
                        "installedBaseReference (entry id + inventory type)"
                    ),
                )
            entry, state = client.read_by_id(
                entry_id=reference.id,
                inventory_type=reference.inventoryType,
                item_label=label,
                correlation_id=correlation_id,
            )
            if state != installed_base.REQUIRED_ENTRY_STATE:
                # The entry exists but is not active — 400 naming the item,
                # the entry and its state (the spec's terminated scenario).
                raise TmfApiError(
                    TmfErrorKind.VALIDATION,
                    reason="InstalledBaseValidationFailed",
                    message=(
                        f"{label} references installed-base entry "
                        f"'{reference.id}' which is in state "
                        f"'{state or 'unknown'}'; only 'active' entries may "
                        "be referenced"
                    ),
                )
            validated_references[item.id] = (
                reference.id,
                reference.inventoryType,
                entry.sourceSystem,
                entry.readAt,
            )

    # 6. Agreement path (D13/D14 corrected — the reference is the trigger):
    #    an order carrying an ``agreementReference`` undergoes the agreement
    #    read + verification + contracted-value validation **regardless of
    #    the fired rule's targetPath**; ``intake_path`` is ``agreement`` iff a
    #    reference is carried. The routing rules' role is to reject
    #    mis-routed reference-less orders (step 3) — they do not suppress the
    #    agreement read for an order that carries a reference. Failures
    #    **raise** — the idempotency key is not consumed, so a 503-retry
    #    creates exactly one order (D11).
    validation_results: dict[str, Any] | None = None
    # An agreement-path revision — including a child-order revision whose
    # agreement reference was inherited from the original child — undergoes
    # the delivered agreement read/verification and contracted-value validation
    # (F-03: the inherited reference places it on the agreement path).
    if body.agreementReference is not None:
        agreement_ref = body.agreementReference
        # The derived, deterministic hub key (design › Agreement client): a
        # retry of the same order re-invokes (a failed result does not
        # consume the hub's key); a completed result is replayed within the
        # hub's idempotency window.
        hub_key = f"agreement-read:{submission_key or external_id or correlation_id}"
        agreement_model = deps.get_agreement_client().read(
            agreement_id=agreement_ref.id,
            idempotency_key=hub_key,
            correlation_id=correlation_id,
        )
        agreement.verify_agreement(agreement=agreement_model, order=body_dict)
        validation_rule_rows = db.transaction(
            lambda conn: repository.list_active_contracted_value_rules(conn),
            provider=deps.get_provider(),
        )
        validation_results = validation.validate_contracted_values(
            order=body_dict,
            agreement=agreement_model,
            rules=validation_rule_rows,
        )

    # 7. The acceptance transaction.
    created_at = datetime.now(UTC)

    def work(conn: Any) -> tuple[str, list[OutboxRow], dict[str, Any]]:
        order_id = repository.insert_order(
            conn,
            external_id=external_id,
            order_payload=body_dict,
            category=body.category,
            description=body.description,
            priority=body.priority,
            requested_start_date=body.requestedStartDate,
            requested_completion_date=body.requestedCompletionDate,
            agreement_reference_id=(
                body.agreementReference.id if body.agreementReference else None
            ),
            agreement_reference_href=(
                body.agreementReference.href if body.agreementReference else None
            ),
            intake_path=intake_path,
            contracted_value_validation=validation_results,
        )
        # The hierarchy classification and roll-up key (server-assigned;
        # contract › ProductOrder.orderClassification): stamp the computed
        # classification in this same transaction; a child order (and a
        # child-order revision, inheriting the original child's references) is
        # linked to its parent (the roll-up key) and its referenced project's
        # external id (typed text, never an FK). Only a counting child order
        # triggers the parent roll-up — a revision is excluded from every
        # roll-up (task 3.5, threat-model E3).
        linked_parent_id: str | None = None
        if order_classification in ("child", "childRevision") and (
            body.parentOrderReference is not None and body.projectReference is not None
        ):
            stored_parent_id = _canonical_parent_order_id(body.parentOrderReference.id)
            conn.execute(
                _LINK_CHILD_ORDER,
                (
                    stored_parent_id,
                    order_classification,
                    body.projectReference.id,
                    order_id,
                ),
            )
            if order_classification == "child":
                linked_parent_id = stored_parent_id
        else:
            conn.execute(_SET_ORDER_CLASSIFICATION, (order_classification, order_id))
        # add-entity-audit-trail (design › Workflows 6): the order's ``create``
        # entry — entity = the externalId natural key (the business handle; the
        # internal uuid only for a keyless order), order_id = the internal uuid,
        # in this same transaction. Actor = the submitting principal / async
        # intake system.
        audit.write(
            conn,
            entity_type="productOrder",
            entity_id=external_id or order_id,
            action="create",
            actor=actor,
            correlation_id=correlation_id,
            order_id=order_id,
            new_values={"state": "acknowledged", "intakePath": intake_path},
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
                reference = validated_references.get(item.id)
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
                    # The validated installed-base reference is recorded in
                    # the SAME transaction as the order (task 5.3 — the 2.3
                    # columns; text, not a foreign key).
                    installed_base_entry_id=reference[0] if reference else None,
                    installed_base_inventory_type=reference[1] if reference else None,
                    installed_base_source_system=reference[2] if reference else None,
                    installed_base_read_at=(
                        _parse_read_at(reference[3])
                        if reference and reference[3]
                        else None
                    ),
                )
            except psycopg.errors.UniqueViolation as exc:
                raise TmfApiError(
                    TmfErrorKind.VALIDATION,
                    reason="InvalidInput",
                    message=f"Duplicate item id '{item.id}' (productOrderItem[{index}])",
                ) from exc
            # add-entity-audit-trail: the item's ``create`` entry — entity =
            # the item_key (the caller-facing handle), new_values =
            # {action, quantity, productSpecification ref} (design › Workflows
            # 6), in this same transaction.
            audit.write(
                conn,
                entity_type="productOrderItem",
                entity_id=item.id,
                action="create",
                actor=actor,
                correlation_id=correlation_id,
                order_id=order_id,
                new_values={
                    "action": item.action,
                    "quantity": item.quantity,
                    "productSpecification": item.product.productSpecification.id,
                },
            )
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
            # add-entity-audit-trail (design › Workflows 6): the revision — a
            # ``revise`` entry on the ORIGINAL order (entity = its externalId),
            # context carrying the per-item change list, in this same
            # transaction. The submitting actor is the revision's submitter.
            original = repository.load_order(conn, original_order_id)
            original_external_id = original["external_id"] if original else None
            # The per-item diffs, computed ONCE in this transaction (m-2088):
            # the ``revise`` entry's ``changes`` list below and the per-item
            # ``update`` entries share them. RC-AUD-5: a TMF622 revision
            # resubmits the FULL item list (every action reads "add"), so
            # ``changes`` lists only the items that actually CHANGED (a
            # non-empty diff) or were ADDED (no matching original ``item_key``)
            # — unchanged items are not changes (the real old/new diffs live
            # in the per-item ``update`` entries).
            diffs = (
                revision_item_diffs(original["items"], body.productOrderItem)
                if original is not None
                else []
            )
            changed_keys = {diff.item_key for diff in diffs}
            original_keys = (
                {str(item["item_key"]) for item in original["items"]}
                if original is not None
                else set()
            )
            change_list = [
                {"itemKey": item.id, "action": item.action}
                for item in body.productOrderItem
                if item.id in changed_keys or item.id not in original_keys
            ]
            audit.write(
                conn,
                entity_type="productOrder",
                entity_id=original_external_id or original_order_id,
                action="revise",
                actor=actor,
                correlation_id=correlation_id,
                order_id=original_order_id,
                context={"revisionOrderId": order_id, "changes": change_list},
            )
            # add-entity-audit-trail (design › Workflows 6, m-2088 ruling):
            # the per-item ``update`` entries for MODIFIED items — the diff is
            # computed above, in this same transaction, from the original item
            # rows loaded above. An empty diff yields NO entry (no fabricated
            # changes) and added items ride the generic per-item ``create``
            # above. Entity = the ``item_key``, ``order_id`` = the ORIGINAL
            # order's uuid, actor = the revision's submitter, context
            # ``{revisionOrderId}``.
            if original is not None:
                for diff in diffs:
                    audit.write(
                        conn,
                        entity_type="productOrderItem",
                        entity_id=diff.item_key,
                        action="update",
                        actor=actor,
                        correlation_id=correlation_id,
                        order_id=original_order_id,
                        old_values=diff.old_values,
                        new_values=diff.new_values,
                        context={"revisionOrderId": order_id},
                    )
        # Order-customer projection (task 2.3; ADR-0049; design › Data model
        # §2 accept points): the effective customer set is written in this
        # same transaction so the order and its projection commit or roll back
        # together (T-25). Own customer references → own rows; a revision with
        # none inherits the supplemented order's current rows (zero rows when
        # it has no customer — fail closed, T-5/T-6); a non-revision with no
        # customer reference writes nothing.
        own_keys = list(dict.fromkeys(validation.customer_party_ids(body_dict)))
        if own_keys:
            repository.replace_order_customers(
                conn, order_id, own_keys, inherited=False
            )
        elif original_order_id is not None:
            repository.copy_order_customers(
                conn,
                source_order_id=original_order_id,
                target_order_id=order_id,
                inherited=True,
            )
        # The create event — same transaction (exactly one per acceptance).
        # The agreement reference, the intake path and the validation results
        # ride the ProductOrder resource that is the event payload (D6).
        resource = _build_resource(
            order_id=order_id,
            body=body,
            body_dict=body_dict,
            created_at=created_at,
            intake_path=intake_path,
            order_classification=order_classification,
            validation_results=validation_results,
            validated_references=validated_references,
        )
        rows = [
            events.write_create_event(
                conn,
                order_id=order_id,
                resource=resource,
                correlation_id=correlation_id,
            )
        ]
        # Umbrella roll-up hook (ADR-0044): a child acceptance re-evaluates the
        # umbrella in this same transaction. The accepted child starts
        # `acknowledged`, so this normally changes nothing and publishes no
        # parent event; an umbrella in an own-flow state is never moved.
        if linked_parent_id is not None:
            parent_row = rollup.apply_rollup(
                conn,
                linked_parent_id,
                correlation_id=correlation_id,
                actor=actor,
            )
            if parent_row is not None:
                rows.append(parent_row)
        return order_id, rows, resource

    try:
        order_id, outbox_rows, resource = db.transaction(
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

    # 8. After commit: publish (failure absorbed — the sweeper recovers).
    events.publish_rows(outbox_rows, provider=deps.get_provider())

    # 9. 201 + Location + the order resource.
    return AcceptResult(
        response=TmfResponse(201, resource, headers={"Location": resource["href"]}),
        outcome="accepted",
        order_id=order_id,
    )


def _parse_read_at(value: str) -> datetime:
    """Parse the entry's ``readAt`` stamp (ISO 8601) for the timestamptz
    column. A malformed stamp is **substituted with ``now(UTC)``** — the stamp
    is inventory-sync's own read timestamp, so a malformed value is a
    platform-side anomaly, never the sender's fault; acceptance is not failed
    over it and the recorded stamp is best-effort (RC-IB-6: the docstring now
    matches the code — it previously claimed a clean failure)."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        parsed = datetime.now(UTC)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _build_resource(
    *,
    order_id: str,
    body: ProductOrderCreate,
    body_dict: dict[str, Any],
    created_at: datetime,
    intake_path: str,
    order_classification: str,
    validation_results: dict[str, Any] | None,
    validated_references: dict[str, tuple[str, str, str | None, str | None]]
    | None = None,
) -> dict[str, Any]:
    """The accepted ``ProductOrder`` resource as returned (and as carried by
    ``ProductOrderCreateEvent`` — the full resource, AR-6). The intake
    additions (D12): ``intakePath`` (server-assigned at acceptance), the
    ``agreementReference`` extension (when carried) and the
    ``contractedValueValidation`` results (agreement path only). The hierarchy
    additions (this change): the server-assigned ``orderClassification`` and
    the ``parentOrderReference`` / ``projectReference`` extensions when
    carried (a child order) — all carried on the create event."""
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
    if body.agreementReference is not None:
        reference: dict[str, Any] = {"id": body.agreementReference.id}
        if body.agreementReference.href is not None:
            reference["href"] = body.agreementReference.href
        if body.agreementReference.type is not None:
            reference["@type"] = body.agreementReference.type
        resource["agreementReference"] = reference
    # The parent-order and project references are present on child orders and
    # child-order revisions only (contract › ProductOrder.parentOrderReference /
    # projectReference); an umbrella revision may name a project reference as
    # the release-view lookup context but does not carry it on the resource.
    if order_classification in ("child", "childRevision"):
        if body.parentOrderReference is not None:
            parent_reference: dict[str, Any] = {"id": body.parentOrderReference.id}
            if body.parentOrderReference.href is not None:
                parent_reference["href"] = body.parentOrderReference.href
            if body.parentOrderReference.type is not None:
                parent_reference["@type"] = body.parentOrderReference.type
            resource["parentOrderReference"] = parent_reference
        if body.projectReference is not None:
            project_reference: dict[str, Any] = {"id": body.projectReference.id}
            if body.projectReference.href is not None:
                project_reference["href"] = body.projectReference.href
            if body.projectReference.type is not None:
                project_reference["@type"] = body.projectReference.type
            resource["projectReference"] = project_reference
    resource["orderClassification"] = order_classification
    resource["intakePath"] = intake_path
    if validation_results is not None:
        resource["contractedValueValidation"] = validation_results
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
        # The validated installed-base reference rides the item (task 5.3 —
        # inherited by ProductOrderCreateEvent via the OpenAPI ProductOrder
        # schema ref; no asyncapi edit).
        ib_reference = (validated_references or {}).get(item.id)
        if ib_reference is not None:
            entry_id, inventory_type, source_system, read_at = ib_reference
            installed_reference: dict[str, Any] = {
                "id": entry_id,
                "inventoryType": inventory_type,
            }
            if source_system is not None:
                installed_reference["sourceSystem"] = source_system
            if read_at is not None:
                installed_reference["readAt"] = read_at
            item_resource["installedBaseReference"] = installed_reference
        items_resource.append(item_resource)
    resource["productOrderItem"] = items_resource
    resource["creationDate"] = created_at.isoformat()
    return resource


# --------------------------------------------------------------------------
# The two entries
# --------------------------------------------------------------------------


def create_product_order(request: TmfRequest) -> TmfResponse:
    """The sync entry's core: authorize (fail-closed Cedar), then accept."""
    orders.authorize_command()
    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="A JSON request body is required",
        )
    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else ""
    result = _accept(
        request.json,
        external_id_attribute=None,
        correlation_id=correlation_id,
        # The audit actor: the verified caller (sync entry — design D8).
        actor=audit.actor_for(current_caller()),
        # The caller-supplied idempotency key (the gateway resolves header
        # first, then the natural key) — the agreement read's derived hub key
        # is deterministic per submission.
        submission_key=request.headers.get("idempotency-key"),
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

    The audit actor is the configured async intake system
    (``GALAXY_ASYNC_INTAKE_SYSTEM_ID`` — the consumer has no JWT; design D8,
    threat-model T-5/S-1), falling back to the component id.
    """
    return _accept(
        body_dict,
        external_id_attribute=external_id_attribute,
        correlation_id=correlation_id,
        actor=audit.async_actor(),
    )


create_handler = tmf_handler(
    create_product_order,
    idempotency=IdempotencySpec(required=True),
    handler_name="productOrder.create",
    auth=auth_config(),
)
