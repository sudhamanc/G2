"""Contracted-value validation (design › Domain model — task 3.2).

For agreement-path orders the ordered values are validated against the
agreement's contracted values using the active contracted-value validation
rules (``priority`` order — the caller loads them). Each rule compares an
ordered value (item quantity, item characteristic or requested date) against
the corresponding contracted value; ``orderedValue comparison
contractedValue`` must hold.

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

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from galaxy_common.tmf import TmfApiError, TmfErrorKind

from product_ordering.agreement import Agreement, AgreementItem

__all__ = [
    "ValidationViolation",
    "validate_contracted_values",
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


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _as_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _equals(left: Any, right: Any) -> bool:
    """Type-aware equality (booleans never equal numbers; date-time strings
    compare by parsed instant)."""
    if isinstance(left, bool) or isinstance(right, bool):
        return (
            isinstance(left, bool) and isinstance(right, bool) and bool(left == right)
        )
    if _is_number(left) and _is_number(right):
        return bool(left == right)
    if isinstance(left, str) and isinstance(right, str):
        left_dt = _as_datetime(left)
        right_dt = _as_datetime(right)
        if left_dt is not None and right_dt is not None:
            return bool(left_dt == right_dt)
        return left == right
    return False


def _compare(left: Any, right: Any) -> int | None:
    """``-1``/``0``/``1`` for ordered values (numbers and date-times);
    ``None`` when the pair is not comparable (a violation — fail closed)."""
    if _is_number(left) and _is_number(right):
        return -1 if left < right else (1 if left > right else 0)
    if isinstance(left, str) and isinstance(right, str):
        left_dt = _as_datetime(left)
        right_dt = _as_datetime(right)
        if left_dt is not None and right_dt is not None:
            return -1 if left_dt < right_dt else (1 if left_dt > right_dt else 0)
    return None


def _holds(comparison: str, ordered: Any, contracted: Any) -> bool:
    """``orderedValue comparison contractedValue``; an incomparable pair is
    False (a violation — never a silent pass)."""
    if comparison == "eq":
        return _equals(ordered, contracted)
    if comparison == "between":
        if not isinstance(contracted, list) or len(contracted) != 2:
            return False
        against_low = _compare(ordered, contracted[0])
        against_high = _compare(ordered, contracted[1])
        if against_low is None or against_high is None:
            return False
        return against_low >= 0 and against_high <= 0
    if comparison == "in":
        if not isinstance(contracted, list):
            return False
        return any(_equals(ordered, candidate) for candidate in contracted)
    result = _compare(ordered, contracted)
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
