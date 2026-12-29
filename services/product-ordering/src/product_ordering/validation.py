"""Contracted-value validation (design › Domain model — task 3.2), child-order
hierarchy reference validation and the released-site gate (design › Workflows ›
child-order intake steps 3–4 — tasks 3.3/3.4).

Contracted-value validation: for agreement-path orders the ordered values are
validated against the agreement's contracted values using the active
contracted-value validation rules (``priority`` order — the caller loads them).
Each rule compares an ordered value (item quantity, item characteristic or
requested date) against the corresponding contracted value; ``orderedValue
comparison contractedValue`` must hold.

- Order items are matched to agreement items by ``productSpecification.id``
  (D16 — first match when duplicated). An order item with **no** matching
  agreement item is a violation ("agreement '<id>' has no contracted item for
  product specification '<spec>'") — an agreement-path order must be fully
  covered by the agreement's contracted items.
- **All** violations are collected and, if any, the order is rejected with a
  TMF ``400 ContractedValueViolation`` **enumerating each** (item, ordered
  value, contracted value); nothing is stored.
- Incomparable / type-mismatched values are **violations** (fail closed —
  never a silent pass; threat-model T-15).
- On success the **passing** checks are recorded on the order
  (``contractedValueValidation`` — only ``pass`` outcomes are ever recorded;
  a violation rejects the order).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from galaxy_common.tmf import TmfApiError, TmfErrorKind

from product_ordering import deps
from product_ordering.agreement import Agreement, AgreementItem
from product_ordering.comparison import compare, equals
from product_ordering.project_client import ProjectReleaseView
from product_ordering.routing import ORDER_CLASSIFICATIONS

__all__ = [
    "FINAL_ROLLUP_STATES",
    "ParentOrder",
    "ValidationViolation",
    "customer_party_ids",
    "get_project_management_client",
    "read_order_project_release_view",
    "read_project_release_view",
    "require_child_reference_presence",
    "validate_child_project",
    "validate_child_revision_customer",
    "validate_child_sites",
    "validate_contracted_values",
    "validate_parent_reference",
    "validate_umbrella_revision_customer",
    "validate_umbrella_revision_linkage",
]

#: The comparison enum (contract › ContractedValueValidationRule).
COMPARISONS = frozenset({"lte", "gte", "eq", "between", "in"})

#: The ordered-value selector kinds (contract › OrderedValueSelector).
ORDERED_KINDS = frozenset(
    {
        "itemQuantity",
        "itemCharacteristic",
        "requestedStartDate",
        "requestedCompletionDate",
    }
)


@dataclass(frozen=True)
class ValidationViolation:
    """One contracted-value violation (enumerated in the 400 message)."""

    rule_id: str
    rule_name: str
    subject: str
    ordered_value: Any
    contracted_value: Any
    reason: str


# --------------------------------------------------------------------------
# Comparison primitives — shared pure implementation
# (product_ordering.comparison; RC-IA-5: one source of truth for routing +
# validation, RC-IA-3 fail-closed awareness handling lives there).
# --------------------------------------------------------------------------


def _holds(comparison: str, ordered: Any, contracted: Any) -> bool:
    """``orderedValue comparison contractedValue``; an incomparable pair is
    False (a violation — never a silent pass)."""
    if comparison == "eq":
        return equals(ordered, contracted)
    if comparison == "between":
        if not isinstance(contracted, list) or len(contracted) != 2:
            return False
        against_low = compare(ordered, contracted[0])
        against_high = compare(ordered, contracted[1])
        if against_low is None or against_high is None:
            return False
        return against_low >= 0 and against_high <= 0
    if comparison == "in":
        if not isinstance(contracted, list):
            return False
        return any(equals(ordered, candidate) for candidate in contracted)
    result = compare(ordered, contracted)
    if result is None:
        return False
    if comparison == "lte":
        return result <= 0
    if comparison == "gte":
        return result >= 0
    return False  # unreachable for the validated enum


def _item_spec_id(item: Mapping[str, Any]) -> str | None:
    product = item.get("product")
    if not isinstance(product, Mapping):
        return None
    spec = product.get("productSpecification")
    if isinstance(spec, Mapping):
        identifier = spec.get("id")
        if isinstance(identifier, str) and identifier:
            return identifier
    return None


def _item_characteristic(item: Mapping[str, Any], name: str) -> Any:
    """The value of the named characteristic on an order item, or a sentinel
    when it is not carried."""
    product = item.get("product")
    if not isinstance(product, Mapping):
        return None
    characteristics = product.get("productCharacteristic")
    if not isinstance(characteristics, list):
        return None
    for characteristic in characteristics:
        if isinstance(characteristic, Mapping) and characteristic.get("name") == name:
            return characteristic.get("value")
    return None


_MISSING = object()


def _match_agreement_item(
    agreement: Agreement, spec_id: str | None
) -> AgreementItem | None:
    """The agreement item whose ``productSpecification.id`` equals the order
    item's spec id (D16 — first match when duplicated)."""
    if spec_id is None:
        return None
    for item in agreement.agreementItem:
        if (
            item.productSpecification is not None
            and item.productSpecification.id == spec_id
        ):
            return item
    return None


def _contracted_item_value(
    agreement_item: AgreementItem, kind: str, characteristic_name: str | None
) -> Any:
    """The contracted value from a matched agreement item (``_MISSING`` when
    the agreement item does not carry it)."""
    if kind == "agreementItemQuantity":
        return (
            agreement_item.quantity if agreement_item.quantity is not None else _MISSING
        )
    # agreementItemCharacteristic
    name = characteristic_name or ""
    for characteristic in agreement_item.productCharacteristic or []:
        if characteristic.name == name:
            return characteristic.value
    return _MISSING


def _field_label(kind: str) -> str:
    """The ``field`` label recorded on a check (contract ›
    ContractedValueCheck.field)."""
    if kind == "itemQuantity":
        return "quantity"
    if kind == "itemCharacteristic":
        return "characteristic"
    return kind  # requestedStartDate / requestedCompletionDate


def _describe(value: Any) -> str:
    if value is _MISSING:
        return "no contracted value"
    if isinstance(value, str):
        return f"'{value}'"
    return repr(value)


def validate_contracted_values(
    *,
    order: Mapping[str, Any],
    agreement: Agreement,
    rules: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Validate the submitted order's values against the agreement's
    contracted values.

    ``rules`` are the **active** contracted-value validation rules in stored
    evaluation order (the caller loads them). Returns the recorded
    ``ContractedValueValidationResults`` (passing checks only) on success;
    raises ``400 ContractedValueViolation`` enumerating **every** violation
    on failure (nothing is stored — the caller's idempotency key is not
    consumed, D11).
    """
    violations: list[ValidationViolation] = []
    checks: list[dict[str, Any]] = []
    items = [
        item
        for item in (order.get("productOrderItem") or [])
        if isinstance(item, Mapping)
    ]

    for rule in rules:
        rule_id = str(rule.get("id", ""))
        rule_name = str(rule.get("name", ""))
        ordered_selector = rule.get("ordered_value") or {}
        contracted_selector = rule.get("contracted_value") or {}
        ordered_kind = str(ordered_selector.get("kind", ""))
        contracted_kind = str(contracted_selector.get("kind", ""))
        comparison = str(rule.get("comparison", ""))
        characteristic_name = ordered_selector.get("characteristicName")
        if comparison not in COMPARISONS:
            # Defensive: a stored rule outside the enum fails closed.
            violations.append(
                ValidationViolation(
                    rule_id=rule_id,
                    rule_name=rule_name,
                    subject="rule",
                    ordered_value=None,
                    contracted_value=None,
                    reason=f"comparison '{comparison}' is not a valid comparison",
                )
            )
            continue

        if ordered_kind in ("itemQuantity", "itemCharacteristic"):
            # Item-level: each order item against its matched agreement item.
            for index, item in enumerate(items):
                label = f"productOrderItem[{index}]"
                spec_id = _item_spec_id(item)
                if spec_id is not None:
                    label = f"{label} (product specification '{spec_id}')"
                if ordered_kind == "itemQuantity":
                    ordered = item.get("quantity")
                    field = "quantity"
                else:
                    ordered = _item_characteristic(item, str(characteristic_name or ""))
                    field = "characteristic"
                if ordered is None:
                    violations.append(
                        ValidationViolation(
                            rule_id=rule_id,
                            rule_name=rule_name,
                            subject=label,
                            ordered_value=None,
                            contracted_value=None,
                            reason=(
                                f"{label} carries no ordered value for rule "
                                f"'{rule_name}'"
                            ),
                        )
                    )
                    continue
                agreement_item = _match_agreement_item(agreement, spec_id)
                if agreement_item is None:
                    violations.append(
                        ValidationViolation(
                            rule_id=rule_id,
                            rule_name=rule_name,
                            subject=label,
                            ordered_value=ordered,
                            contracted_value=None,
                            reason=(
                                f"agreement '{agreement.id}' has no contracted "
                                f"item for product specification '{spec_id}'"
                            ),
                        )
                    )
                    continue
                contracted = _contracted_item_value(
                    agreement_item, contracted_kind, characteristic_name
                )
                if contracted is _MISSING:
                    violations.append(
                        ValidationViolation(
                            rule_id=rule_id,
                            rule_name=rule_name,
                            subject=label,
                            ordered_value=ordered,
                            contracted_value=None,
                            reason=(
                                f"the matched agreement item for product "
                                f"specification '{spec_id}' carries no contracted "
                                f"value for rule '{rule_name}'"
                            ),
                        )
                    )
                    continue
                if _holds(comparison, ordered, contracted):
                    checks.append(
                        {
                            "ruleId": rule_id,
                            "ruleName": rule_name,
                            "itemId": str(item.get("id", "")),
                            "field": field,
                            **(
                                {"characteristicName": characteristic_name}
                                if field == "characteristic" and characteristic_name
                                else {}
                            ),
                            "orderedValue": ordered,
                            "contractedValue": contracted,
                            "outcome": "pass",
                        }
                    )
                else:
                    violations.append(
                        ValidationViolation(
                            rule_id=rule_id,
                            rule_name=rule_name,
                            subject=label,
                            ordered_value=ordered,
                            contracted_value=contracted,
                            reason=(
                                f"ordered value {_describe(ordered)} does not "
                                f"satisfy '{comparison}' against contracted value "
                                f"{_describe(contracted)}"
                            ),
                        )
                    )
        else:
            # Order-level: the requested dates against the agreement period.
            if ordered_kind == "requestedStartDate":
                ordered = order.get("requestedStartDate")
            else:
                ordered = order.get("requestedCompletionDate")
            if ordered is None:
                violations.append(
                    ValidationViolation(
                        rule_id=rule_id,
                        rule_name=rule_name,
                        subject="order",
                        ordered_value=None,
                        contracted_value=None,
                        reason=(
                            f"the order carries no {ordered_kind} for rule "
                            f"'{rule_name}'"
                        ),
                    )
                )
                continue
            period = agreement.agreementPeriod
            contracted = (
                period.endDateTime
                if contracted_kind == "agreementPeriodEnd"
                else period.startDateTime
            )
            if contracted is None:
                violations.append(
                    ValidationViolation(
                        rule_id=rule_id,
                        rule_name=rule_name,
                        subject="order",
                        ordered_value=ordered,
                        contracted_value=None,
                        reason=(
                            f"agreement '{agreement.id}' carries no "
                            f"{contracted_kind} for rule '{rule_name}'"
                        ),
                    )
                )
                continue
            if _holds(comparison, ordered, contracted):
                checks.append(
                    {
                        "ruleId": rule_id,
                        "ruleName": rule_name,
                        "field": _field_label(ordered_kind),
                        "orderedValue": ordered,
                        "contractedValue": contracted,
                        "outcome": "pass",
                    }
                )
            else:
                violations.append(
                    ValidationViolation(
                        rule_id=rule_id,
                        rule_name=rule_name,
                        subject="order",
                        ordered_value=ordered,
                        contracted_value=contracted,
                        reason=(
                            f"ordered value {_describe(ordered)} does not "
                            f"satisfy '{comparison}' against contracted value "
                            f"{_describe(contracted)}"
                        ),
                    )
                )

    if violations:
        enumerated = "; ".join(
            f"{violation.subject}: {violation.reason}" for violation in violations
        )
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="ContractedValueViolation",
            message=(
                f"Order does not satisfy the contracted values of agreement "
                f"'{agreement.id}': {enumerated}"
            ),
        )

    return {
        "validatedAt": datetime.now(UTC).isoformat(),
        "agreementId": agreement.id,
        "checks": checks,
    }


# ==========================================================================
# Child-order hierarchy reference validation (task 3.3)
# ==========================================================================

#: The final roll-up states that block a new child order (spec › "Child orders
#: cannot extend an umbrella whose roll-up is final"): a child order naming an
#: umbrella in one of these states is `409 ParentRollupFinal`.
FINAL_ROLLUP_STATES: frozenset[str] = frozenset({"completed", "failed", "partial"})


@dataclass(frozen=True)
class ParentOrder:
    """The local snapshot of a referenced parent order used by the child
    reference validation (one indexed row read — no repository round trips)."""

    id: str
    state: str
    order_classification: str | None
    parent_order_id: str | None
    intake_path: str | None
    agreement_reference_id: str | None
    order_payload: Mapping[str, Any]


def customer_party_ids(order: Mapping[str, Any]) -> list[str]:
    """The party ids the order names with ``role: "customer"`` (mirrors the
    agreement verification helper: ``partyOrPartyRole.id``, tolerating a flat
    ``id`` on the entry)."""
    ids: list[str] = []
    related = order.get("relatedParty")
    if not isinstance(related, list):
        return ids
    for entry in related:
        if not isinstance(entry, Mapping) or entry.get("role") != "customer":
            continue
        party = entry.get("partyOrPartyRole")
        if isinstance(party, Mapping):
            identifier = party.get("id")
            if isinstance(identifier, str) and identifier:
                ids.append(identifier)
            continue
        identifier = entry.get("id")
        if isinstance(identifier, str) and identifier:
            ids.append(identifier)
    return ids


def _invalid_reference(message: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.VALIDATION, reason="InvalidReference", message=message
    )


def _require_revision_customer_match(
    *,
    supplemented_order_id: str,
    supplemented_label: str,
    revision_label: str,
    supplemented_customers: list[str],
    revision_order: Mapping[str, Any],
    reference_suffix: str = "",
) -> None:
    """The cross-tenant customer guard shared by every revision path: the
    revision's ``relatedParty`` ``role: customer`` ids MUST be present and
    intersect the supplemented order's — absent, empty or non-intersecting is
    ``400 InvalidReference`` naming the supplemented order (threat-model
    TM-01/E4)."""
    if not supplemented_customers:
        raise _invalid_reference(
            f"the supplemented {supplemented_label} '{supplemented_order_id}' "
            "carries no customer party; the revision's customer could not be "
            "verified"
        )
    revision_customers = customer_party_ids(revision_order)
    if not revision_customers:
        raise _invalid_reference(
            f"the {revision_label} names no customer party; a revision must "
            f"name the supplemented {supplemented_label} "
            f"'{supplemented_order_id}' customer "
            f"'{supplemented_customers[0]}'{reference_suffix}"
        )
    if not set(supplemented_customers) & set(revision_customers):
        raise _invalid_reference(
            f"the {revision_label}'s customer '{revision_customers[0]}' does "
            f"not match the supplemented {supplemented_label} "
            f"'{supplemented_order_id}' (customer "
            f"'{supplemented_customers[0]}'); a revision cannot change another "
            f"customer's {supplemented_label}{reference_suffix}"
        )


def validate_child_revision_customer(
    *,
    child_order_id: str,
    child_order: Mapping[str, Any],
    revision_order: Mapping[str, Any],
) -> None:
    """The child-order revision cross-tenant guard (SEC-5 / threat-model
    TM-01/E4).

    The revision's ``relatedParty`` ``role: customer`` ids MUST be present and
    intersect the supplemented child order's customer ids — a revision naming
    no customer or another customer is ``400 InvalidReference`` naming the
    supplemented child order. A local read of the already-loaded original
    payload: no project-management call is made.
    """
    _require_revision_customer_match(
        supplemented_order_id=child_order_id,
        supplemented_label="child order",
        revision_label="child-order revision",
        supplemented_customers=customer_party_ids(child_order),
        revision_order=revision_order,
    )


def validate_umbrella_revision_customer(
    *,
    umbrella_order_id: str,
    umbrella_order: Mapping[str, Any],
    revision_order: Mapping[str, Any],
    reference_suffix: str = "",
) -> None:
    """The umbrella-revision cross-tenant guard (SEC-6 / threat-model TM-01/E4).

    The revision's ``relatedParty`` ``role: customer`` ids MUST be present and
    intersect the supplemented umbrella order's customer ids — a revision
    naming no customer or another customer is ``400 InvalidReference`` naming
    the supplemented umbrella order.
    """
    _require_revision_customer_match(
        supplemented_order_id=umbrella_order_id,
        supplemented_label="umbrella order",
        revision_label="umbrella revision",
        supplemented_customers=customer_party_ids(umbrella_order),
        revision_order=revision_order,
        reference_suffix=reference_suffix,
    )


def require_child_reference_presence(
    *, has_parent: bool, has_project: bool, has_agreement: bool
) -> None:
    """The pure missing-reference checks of a child order (no I/O).

    Each missing reference is a `400 InvalidReference` naming the reference
    and the reason; a `projectReference` without a `parentOrderReference` is
    an incomplete child order, never an umbrella order.
    """
    if has_project and not has_parent:
        raise _invalid_reference(
            "A projectReference without a parentOrderReference is an "
            "incomplete child order: the child order is missing the "
            "parent-order reference (parentOrderReference); a child order "
            "must carry the parent order, the parent's agreement and the "
            "project"
        )
    if has_parent and not has_project:
        raise _invalid_reference(
            "Child order is missing the project reference (projectReference); "
            "a child order must carry the parent order, the parent's "
            "agreement and the project"
        )
    if not has_agreement:
        raise _invalid_reference(
            "Child order is missing the agreement reference "
            "(agreementReference); a child order must carry the parent "
            "order, the parent's agreement and the project"
        )


def _has_supplements_relationship(payload: Mapping[str, Any]) -> bool:
    relationships = payload.get("orderRelationship")
    if not isinstance(relationships, list):
        return False
    return any(
        isinstance(relationship, Mapping)
        and relationship.get("relationshipType") == "supplements"
        for relationship in relationships
    )


def _effective_parent_classification(parent: ParentOrder) -> str:
    """The parent's classification, deriving it from its stored fields for a
    legacy row whose ``order_classification`` is NULL (pre-change orders)."""
    if (
        isinstance(parent.order_classification, str)
        and parent.order_classification in ORDER_CLASSIFICATIONS
    ):
        return parent.order_classification
    payload = parent.order_payload
    if _has_supplements_relationship(payload):
        return "revision"
    if (
        parent.parent_order_id is not None
        or "parentOrderReference" in payload
        or "projectReference" in payload
    ):
        return "child"
    if (
        parent.intake_path == "agreement"
        or parent.agreement_reference_id is not None
        or "agreementReference" in payload
    ):
        return "umbrella"
    return "transactional"


def _parent_agreement_id(parent: ParentOrder) -> str | None:
    if parent.agreement_reference_id:
        return parent.agreement_reference_id
    payload = parent.order_payload
    reference = payload.get("agreementReference")
    if isinstance(reference, Mapping):
        identifier = reference.get("id")
        if isinstance(identifier, str) and identifier:
            return identifier
    return None


def validate_parent_reference(
    *,
    parent_id: str,
    parent: ParentOrder | None,
    child_order: Mapping[str, Any],
    child_agreement_id: str,
) -> None:
    """Validate the referenced parent order of a child order (local snapshot).

    Checks, in order: the parent exists; is an umbrella order (not a child
    order or revision); **belongs to the child order's customer** (the parent's
    ``relatedParty`` ``role: customer`` ids compared with the child's — a local
    read; threat-model TM-01/E4); its roll-up is not final (`409
    ParentRollupFinal` naming the parent and its state); and the agreement is
    the parent's.
    """
    if parent is None:
        raise _invalid_reference(f"parentOrderReference '{parent_id}' does not exist")
    classification = _effective_parent_classification(parent)
    if classification != "umbrella":
        if classification in ("child", "childRevision"):
            reason = "references a child order; only an umbrella order may be a parent"
        elif classification == "revision" or classification.endswith("Revision"):
            reason = (
                "references a revision order; only an umbrella order may be a parent"
            )
        else:
            reason = (
                f"is a '{classification}' order; only an umbrella order may be a parent"
            )
        raise _invalid_reference(f"parentOrderReference '{parent_id}' {reason}")

    parent_customers = customer_party_ids(parent.order_payload)
    child_customers = customer_party_ids(child_order)
    if not parent_customers:
        raise _invalid_reference(
            f"parentOrderReference '{parent_id}' carries no customer party; "
            "the child order's customer could not be verified"
        )
    if not child_customers:
        raise _invalid_reference(
            f"the child order names no customer party; parentOrderReference "
            f"'{parent_id}' could not be verified"
        )
    if not set(parent_customers) & set(child_customers):
        raise _invalid_reference(
            f"parentOrderReference '{parent_id}' belongs to customer "
            f"'{parent_customers[0]}'; the child order's customer is "
            f"'{child_customers[0]}'; a child order may only reference an "
            "umbrella of its own customer"
        )

    if parent.state in FINAL_ROLLUP_STATES:
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="ParentRollupFinal",
            message=(
                f"parentOrderReference '{parent_id}' is in roll-up state "
                f"'{parent.state}'; a child order cannot extend an umbrella "
                "whose roll-up is final"
            ),
        )

    parent_agreement = _parent_agreement_id(parent)
    if parent_agreement is None or child_agreement_id != parent_agreement:
        raise _invalid_reference(
            f"agreementReference '{child_agreement_id}' is not the parent "
            f"order's agreement; parentOrderReference '{parent_id}' carries "
            f"agreement '{parent_agreement or 'none'}'"
        )


#: The module-level seam for the project-management release-view client (a
#: lazy :class:`~product_ordering.project_client.ProjectClient` in production;
#: unit tests inject a fake on :func:`get_project_management_client`). The
#: component's ``deps`` module is also consulted if it exposes the delivered
#: getter (``deps.get_project_management_client``), so the seam matches the
#: other client accessors as soon as it is wired there.
_project_management_client: Any | None = None


def get_project_management_client() -> Any:
    """The project-management release-view client (injectable seam)."""
    delivered_getter = getattr(deps, "get_project_management_client", None)
    if callable(delivered_getter):
        return delivered_getter()
    global _project_management_client
    if _project_management_client is None:
        from product_ordering import project_client

        _project_management_client = project_client.ProjectClient()
    return _project_management_client


def read_project_release_view(
    project_id: str, *, correlation_id: str = ""
) -> ProjectReleaseView:
    """The one bounded project-management release-view read of child intake
    (ADR-0045): a missing/unreachable/invalid response raises the client's
    `503 ProjectManagementUnavailable`; a 404 raises `400 InvalidReference`."""
    client = get_project_management_client()
    view: ProjectReleaseView = client.get_release_view(
        project_id, correlation_id=correlation_id
    )
    return view


def read_order_project_release_view(
    order_id: str, *, correlation_id: str = ""
) -> ProjectReleaseView:
    """The one bounded order-scoped project-management release-view read of
    umbrella-revision intake (F-01/F-02, ADR-0045): project-management resolves
    the supplemented umbrella order's linked project from its own order-feed
    link. An order-scoped 404 (the order is not yet linked) maps to the client's
    retryable ``503 ProjectManagementUnavailable``."""
    client = get_project_management_client()
    view: ProjectReleaseView = client.get_release_view_for_order(
        order_id, correlation_id=correlation_id
    )
    return view


def _same_identifier(left: str, right: str) -> bool:
    """Whether two reference ids address the same resource (UUIDs compare by
    canonical form; opaque ids compare literally)."""
    if left == right:
        return True
    try:
        return str(uuid.UUID(left)) == str(uuid.UUID(right))
    except (ValueError, AttributeError, TypeError):
        return False


def validate_umbrella_revision_linkage(
    *,
    umbrella_order_id: str,
    umbrella_order: Mapping[str, Any],
    revision_order: Mapping[str, Any],
    revision_project_reference: str | None,
    view: ProjectReleaseView,
) -> None:
    """Validate the umbrella-revision project linkage and a supplied
    ``projectReference`` (design › Workflows › umbrella-revision path check
    step 5; F-01/F-02).

    The linked project's customer MUST belong to the supplemented umbrella
    order's ``relatedParty`` ``role: customer`` ids, and the revision MUST name
    customer party ids that intersect the umbrella's (cross-tenant guard —
    SEC-6; absent, empty or non-intersecting is rejected) — otherwise ``400
    InvalidReference`` naming the supplemented umbrella order. A supplied
    ``projectReference`` is a consistency check only: its ``id`` MUST equal the
    linked project; any mismatch is ``400 InvalidReference`` naming
    ``projectReference``, the supplied id and the supplemented umbrella order.
    It never selects the project.
    """
    umbrella_customers = customer_party_ids(umbrella_order)
    reference_suffix = (
        f"; projectReference '{revision_project_reference}'"
        if revision_project_reference is not None
        else ""
    )
    _require_revision_customer_match(
        supplemented_order_id=umbrella_order_id,
        supplemented_label="umbrella order",
        revision_label="umbrella revision",
        supplemented_customers=umbrella_customers,
        revision_order=revision_order,
        reference_suffix=reference_suffix,
    )
    if view.customerExternalId not in umbrella_customers:
        raise _invalid_reference(
            f"the project linked to supplemented umbrella order "
            f"'{umbrella_order_id}' belongs to customer "
            f"'{view.customerExternalId}', not the umbrella order's customer "
            f"'{umbrella_customers[0]}'{reference_suffix}"
        )
    if revision_project_reference is not None and not _same_identifier(
        revision_project_reference, view.customerProjectId
    ):
        raise _invalid_reference(
            f"projectReference '{revision_project_reference}' is not the project "
            f"of umbrella order '{umbrella_order_id}' (its linked project is "
            f"'{view.customerProjectId}'); an umbrella revision's project is "
            "resolved from the umbrella order's order-feed link and is not "
            "selected by projectReference"
        )


def validate_child_project(
    *, project_id: str, view: ProjectReleaseView, child_order: Mapping[str, Any]
) -> None:
    """Validate the referenced project for a child order (one PM read).

    The project exists (the read itself; a 404 maps to `400 InvalidReference`
    in the client), belongs to the child order's customer and is in state
    `active`. The released-site gate (:func:`validate_child_sites`) is the
    next layer on the same read.
    """
    if view.state != "active":
        raise _invalid_reference(
            f"projectReference '{project_id}' is in state '{view.state}'; "
            "only 'active' projects may be referenced"
        )
    customer_ids = customer_party_ids(child_order)
    if not customer_ids:
        raise _invalid_reference(
            f"the child order names no customer party; projectReference "
            f"'{project_id}' could not be verified"
        )
    if view.customerExternalId not in customer_ids:
        raise _invalid_reference(
            f"projectReference '{project_id}' belongs to customer "
            f"'{view.customerExternalId}'; the child order's customer is "
            f"'{customer_ids[0]}'; a child order may only reference a project "
            "of its own customer"
        )


def _place_label(place: Mapping[str, Any], index: int) -> str:
    """The place's identifying label for an error message (its ``code``, else
    ``id``/``name``, else the positional index)."""
    for key in ("code", "id", "name"):
        value = place.get(key)
        if isinstance(value, str) and value:
            return value
    return f"place[{index}]"


def validate_child_sites(
    *,
    project_id: str,
    view: ProjectReleaseView,
    child_order: Mapping[str, Any],
) -> None:
    """The released-site gate of a child order (design › Workflows ›
    child-order intake step 4; spec › "Child orders target released sites of
    their project").

    A child order MUST name at least one site and every ``place`` MUST be a
    site of the referenced project — matched by ``place[].code`` == the
    release view site's ``siteCode`` — in release state ``released``:

    - no place (absent or empty) → ``400 InvalidReference`` naming the missing
      site;
    - a place with no site code, or not a site of the project → ``400
      InvalidReference`` naming the site (and that it is not a site of the
      project);
    - a site whose release state is not ``released`` → ``409 SiteNotReleased``
      naming the site and its release state.

    The check reuses the release view read for the project validation — no
    second project-management call. Every place is checked in order; the first
    offending place rejects the whole order.
    """
    places = child_order.get("place")
    if not isinstance(places, list) or not places:
        raise _invalid_reference(
            "Child order is missing the site: it carries no place; a child "
            f"order must name at least one released site of project "
            f"'{project_id}'"
        )
    sites = {site.siteCode: site for site in view.sites}
    for index, place in enumerate(places):
        if not isinstance(place, Mapping):
            raise _invalid_reference(
                f"place[{index}] is not a site entry; every place of a child "
                f"order must be a released site of project '{project_id}'"
            )
        code = place.get("code")
        label = _place_label(place, index)
        if not isinstance(code, str) or not code:
            raise _invalid_reference(
                f"Place '{label}' names no site code; every place of a child "
                f"order must be a site of project '{project_id}'"
            )
        site = sites.get(code)
        if site is None:
            raise _invalid_reference(
                f"Place '{code}' is not a site of project '{project_id}'"
            )
        if site.releaseState != "released":
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="SiteNotReleased",
                message=(
                    f"Site '{code}' of project '{project_id}' is in release "
                    f"state '{site.releaseState}'; a child order can only "
                    "target released sites"
                ),
            )
