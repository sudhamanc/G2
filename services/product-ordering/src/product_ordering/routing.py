"""Intake routing rule evaluation (ADR-0019) — one shared pure predicate library.

A routing rule's ``condition`` is **data, not code**: a list of restricted
typed predicates ``{field, op, value}`` combined with implicit AND, evaluated
over the **submitted order only** (no catalog read at routing time). The
module is pure — no ``eval``/``exec``, no expression engine, no I/O, no
clock/randomness, no catalog dependency (threat-model T-5, build-verification
point 2) — so a mis-routed order is rejected before any catalog or agreement
read, and the same library can be reused by any future consumer (dry-run/
preview) without drift.

**Condition vocabulary** (``condition_version = "1.0"``):

| Field | Type | Semantics |
|---|---|---|
| ``productSpecification.id`` | string | any order item's ``product.productSpecification.id`` |
| ``itemCharacteristic.<name>`` | any JSON | a ``productCharacteristic`` value carried on any order item |
| ``siteCount`` | integer | the number of ``place`` entries |
| ``requestedStartDate`` | date-time | the order's requested start date |
| ``requestedCompletionDate`` | date-time | the order's requested completion date |

**Operators:** ``eq``, ``in``, ``between`` (the ADR-0007 set) extended with
the numeric/date comparisons ``gt``, ``gte``, ``lt``, ``lte`` (ADR-0019).
``in`` takes an array; ``between`` a ``[min, max]`` pair; the rest a scalar.

**Evaluation** (design D9): rules are the **enabled** rules in their stored
order (``priority`` ASC, ties by ``created_at`` — the caller loads them in
that order). A rule **matches** when every one of its predicates matches
(implicit AND). **First-match-wins**: the first matching rule's ``target_path``
is the required path; if no rule matches, the default path is ``transactional``.
The decision carries the fired rule (id + name) for the rejection message.

Multi-valued fields (``productSpecification.id``, ``itemCharacteristic.<name>``)
match when **any** carried value satisfies the predicate. A value that cannot
be compared (type mismatch at evaluation time) makes the predicate **not
match** — fail closed toward the rule not firing (save-time validation rejects
the mismatched shapes first, so this is a defensive path only).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from product_ordering.comparison import as_datetime, compare, equals, is_number

__all__ = [
    "CONDITION_VERSION",
    "DEFAULT_PATH",
    "OPERATORS",
    "ORDER_CLASSIFICATIONS",
    "RoutingDecision",
    "RoutingRule",
    "classify_order",
    "describe_match",
    "evaluate",
    "is_known_field",
    "validate_condition",
]

#: The six server-assigned order classifications (contract ›
#: OrderClassification): `umbrella` / `child` / `transactional` for the base
#: orders and the `*Revision` variants classified by the order they supplement.
ORDER_CLASSIFICATIONS: frozenset[str] = frozenset(
    {
        "umbrella",
        "umbrellaRevision",
        "child",
        "childRevision",
        "transactional",
        "transactionalRevision",
    }
)

#: A revision keeps the family of the order it supplements (contract ›
#: ProductOrder.orderClassification).
_REVISION_CLASSIFICATION: dict[str, str] = {
    "umbrella": "umbrellaRevision",
    "umbrellaRevision": "umbrellaRevision",
    "child": "childRevision",
    "childRevision": "childRevision",
    "transactional": "transactionalRevision",
    "transactionalRevision": "transactionalRevision",
}

#: The routing condition vocabulary version this module implements (the
#: ``condition_version`` column; a richer vocabulary — archetype+modifier
#: references, roadmap change 1 — lands as a new version without migrating
#: stored rules).
CONDITION_VERSION = "1.0"

#: The operator set (ADR-0019 — the ADR-0007 set extended with comparisons).
OPERATORS = frozenset({"eq", "in", "between", "gt", "gte", "lt", "lte"})

#: The fixed condition fields. ``itemCharacteristic.<name>`` is the one
#: pattern field (any non-empty ``<name>``).
SPEC_ID_FIELD = "productSpecification.id"
SITE_COUNT_FIELD = "siteCount"
START_DATE_FIELD = "requestedStartDate"
COMPLETION_DATE_FIELD = "requestedCompletionDate"
CHARACTERISTIC_PREFIX = "itemCharacteristic."

#: The default required path when no rule fires (design D9).
DEFAULT_PATH = "transactional"

#: The two target paths (contract › IntakePath).
TARGET_PATHS = frozenset({"transactional", "agreement"})

#: Fields whose values are ordered (``between``/``gt``/``gte``/``lt``/``lte``
#: apply): siteCount (integer) and the requested-date fields (date-time).
_ORDERED_FIELDS = frozenset({SITE_COUNT_FIELD, START_DATE_FIELD, COMPLETION_DATE_FIELD})

#: Fields whose values are strings (``eq``/``in`` only — ordering an opaque
#: id is meaningless, so the comparison operators are rejected at save time).
_STRING_FIELDS = frozenset({SPEC_ID_FIELD})


class InvalidConditionError(ValueError):
    """A condition predicate is invalid (the caller maps it to a TMF 400
    naming the offending field)."""


# --------------------------------------------------------------------------
# The rule and decision shapes
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class RoutingRule:
    """One enabled routing rule in its stored evaluation order.

    ``condition`` is the stored predicate list (already validated at save
    time); ``target_path`` is ``transactional`` or ``agreement``.
    """

    id: str
    name: str
    condition: tuple[dict[str, Any], ...]
    target_path: str


@dataclass(frozen=True)
class RoutingDecision:
    """The routing outcome of one submission.

    ``required_path`` is the path the order must take (the first matching
    rule's ``target_path``, else :data:`DEFAULT_PATH`); ``fired_rule`` is the
    rule that determined it (``None`` when no rule matched — the default).
    """

    required_path: str
    fired_rule: RoutingRule | None


# --------------------------------------------------------------------------
# Value extraction from the submitted order (pure)
# --------------------------------------------------------------------------


def _items(order: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = order.get("productOrderItem")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, Mapping)]


def _order_values(order: Mapping[str, Any], field: str) -> list[Any]:
    """The values the condition field reads from the submitted order.

    Multi-valued fields (``productSpecification.id``,
    ``itemCharacteristic.<name>``) carry one entry per occurrence; the scalar
    fields carry at most one.
    """
    if field == SITE_COUNT_FIELD:
        places = order.get("place")
        return [len(places)] if isinstance(places, list) else [0]
    if field in (START_DATE_FIELD, COMPLETION_DATE_FIELD):
        value = order.get(field)
        return [value] if value is not None else []
    if field == SPEC_ID_FIELD:
        values: list[Any] = []
        for item in _items(order):
            product = item.get("product")
            if not isinstance(product, Mapping):
                continue
            spec = product.get("productSpecification")
            if isinstance(spec, Mapping) and spec.get("id") is not None:
                values.append(spec["id"])
        return values
    if field.startswith(CHARACTERISTIC_PREFIX):
        name = field[len(CHARACTERISTIC_PREFIX) :]
        values = []
        for item in _items(order):
            product = item.get("product")
            if not isinstance(product, Mapping):
                continue
            characteristics = product.get("productCharacteristic")
            if not isinstance(characteristics, list):
                continue
            for characteristic in characteristics:
                if (
                    isinstance(characteristic, Mapping)
                    and characteristic.get("name") == name
                ):
                    values.append(characteristic.get("value"))
        return values
    return []


# --------------------------------------------------------------------------
# Comparison semantics — shared pure primitives (product_ordering.comparison;
# RC-IA-5: one implementation for routing + validation, RC-IA-3 fail-closed
# awareness handling lives there).
# --------------------------------------------------------------------------


def _predicate_matches(predicate: Mapping[str, Any], order: Mapping[str, Any]) -> bool:
    """One predicate over the submitted order (implicit AND within a rule)."""
    field = predicate.get("field")
    op = predicate.get("op")
    if not isinstance(field, str) or op not in OPERATORS:
        return False
    values = _order_values(order, field)
    if not values:
        return False
    expected = predicate.get("value")
    if op == "eq":
        return any(equals(value, expected) for value in values)
    if op == "in":
        if not isinstance(expected, list):
            return False
        return any(
            any(equals(value, candidate) for candidate in expected) for value in values
        )
    if op == "between":
        if not isinstance(expected, list) or len(expected) != 2:
            return False
        low, high = expected
        for value in values:
            against_low = compare(value, low)
            against_high = compare(value, high)
            if against_low is None or against_high is None:
                continue
            if against_low >= 0 and against_high <= 0:
                return True
        return False
    # gt / gte / lt / lte
    for value in values:
        result = compare(value, expected)
        if result is None:
            continue
        if op == "gt" and result > 0:
            return True
        if op == "gte" and result >= 0:
            return True
        if op == "lt" and result < 0:
            return True
        if op == "lte" and result <= 0:
            return True
    return False


# --------------------------------------------------------------------------
# Evaluation (first-match-wins, D9)
# --------------------------------------------------------------------------


def evaluate(rules: Sequence[RoutingRule], order: Mapping[str, Any]) -> RoutingDecision:
    """The routing decision for one submitted order.

    ``rules`` are the **enabled** rules in their stored evaluation order
    (``priority`` ASC, ties by ``created_at`` — the caller loads them in that
    order). The **first** rule whose condition matches (every predicate,
    implicit AND) determines the required path; with no match the default
    path is :data:`DEFAULT_PATH`. The decision carries the fired rule (id +
    name) for the rejection message.
    """
    for rule in rules:
        if rule.target_path not in TARGET_PATHS:
            continue  # defensive: a stored rule outside the enum never fires
        if all(_predicate_matches(p, order) for p in rule.condition):
            return RoutingDecision(required_path=rule.target_path, fired_rule=rule)
    return RoutingDecision(required_path=DEFAULT_PATH, fired_rule=None)


# --------------------------------------------------------------------------
# Match description (the rejection message names the fired rule — D9)
# --------------------------------------------------------------------------

_OP_SYMBOLS = {
    "eq": "==",
    "in": "in",
    "between": "between",
    "gt": ">",
    "gte": ">=",
    "lt": "<",
    "lte": "<=",
}


def describe_match(rule: RoutingRule, order: Mapping[str, Any]) -> str:
    """A human-readable description of why ``rule`` matched ``order`` (the
    contract's rejection example: ``siteCount 12 > 10``)."""
    parts: list[str] = []
    for predicate in rule.condition:
        field = str(predicate.get("field", ""))
        op = str(predicate.get("op", ""))
        expected = predicate.get("value")
        values = _order_values(order, field)
        observed: Any = values[0] if len(values) == 1 else values
        parts.append(f"{field} {observed} {_OP_SYMBOLS.get(op, op)} {expected}")
    return ", ".join(parts)


# --------------------------------------------------------------------------
# Save-time vocabulary validation (pure; ADR-0019 point 4)
# --------------------------------------------------------------------------


def is_known_field(field: str) -> bool:
    """Whether ``field`` is in the condition vocabulary."""
    if field in _ORDERED_FIELDS or field in _STRING_FIELDS:
        return True
    return field.startswith(CHARACTERISTIC_PREFIX) and len(field) > len(
        CHARACTERISTIC_PREFIX
    )


def _is_datetime_string(value: Any) -> bool:
    return isinstance(value, str) and as_datetime(value) is not None


def _scalar_fits(field: str, value: Any) -> bool:
    """Whether ``value`` is a valid ``eq``/``in`` scalar for ``field``."""
    if field == SITE_COUNT_FIELD:
        return isinstance(value, int) and not isinstance(value, bool)
    if field in (START_DATE_FIELD, COMPLETION_DATE_FIELD):
        return _is_datetime_string(value)
    if field in _STRING_FIELDS:
        return isinstance(value, str)
    # itemCharacteristic.<name>: any JSON scalar (the characteristic's type
    # is validated against the spec at catalog validation, not here).
    return isinstance(value, (str, int, float, bool)) or value is None


def _comparison_fits(field: str, value: Any) -> bool:
    """Whether ``value`` is a valid ``gt``/``gte``/``lt``/``lte`` operand for
    ``field``: an integer for siteCount, a date-time string for the requested
    dates, a number or date-time string for an item characteristic (a string
    field — ``productSpecification.id`` — has no ordering)."""
    if field == SITE_COUNT_FIELD:
        return isinstance(value, int) and not isinstance(value, bool)
    if field in (START_DATE_FIELD, COMPLETION_DATE_FIELD):
        return _is_datetime_string(value)
    if field in _STRING_FIELDS:
        return False
    return is_number(value) or _is_datetime_string(value)


# --------------------------------------------------------------------------
# Order hierarchy classification (pure — design › Workflows › child-order
# intake step 2; task 3.3)
# --------------------------------------------------------------------------


def classify_order(
    *,
    is_revision: bool,
    intake_path: str,
    has_parent_reference: bool,
    has_project_reference: bool,
    original_classification: str | None = None,
    original_parent_order_id: str | None = None,
    original_intake_path: str | None = None,
    original_agreement_reference_id: str | None = None,
    original_payload: Mapping[str, Any] | None = None,
) -> str:
    """The server-assigned ``orderClassification`` of a submission (pure).

    - a revision (a ``supplements`` relationship) is classified by the order it
      supplements and is never a new umbrella (`umbrellaRevision`,
      `childRevision`, `transactionalRevision`);
    - a non-revision submission carrying a parent-order or project reference
      is a **child**;
    - otherwise an agreement-path order is an **umbrella**, and everything
      else is **transactional**.

    A legacy supplemented order (classification NULL) is classified from its
    stored hierarchy fields/payload so the revision family is still
    deterministic.
    """
    if is_revision:
        if (
            isinstance(original_classification, str)
            and original_classification in _REVISION_CLASSIFICATION
        ):
            return _REVISION_CLASSIFICATION[original_classification]
        payload = original_payload or {}
        if (
            original_parent_order_id is not None
            or "parentOrderReference" in payload
            or "projectReference" in payload
        ):
            return "childRevision"
        if (
            original_intake_path == "agreement"
            or original_agreement_reference_id is not None
            or "agreementReference" in payload
        ):
            return "umbrellaRevision"
        return "transactionalRevision"
    if has_parent_reference or has_project_reference:
        return "child"
    if intake_path == "agreement":
        return "umbrella"
    return "transactional"


def validate_condition(condition: Any) -> tuple[dict[str, Any], ...]:
    """Validate a routing-rule condition against the vocabulary (save time).

    Raises :class:`InvalidConditionError` naming the offending field when:
    the condition is not a non-empty list of ``{field, op, value}`` objects;
    a field is outside the vocabulary; an ``op`` is outside the operator set;
    or a value's type is mismatched to the field/operator (``gt`` on a string
    field, ``in`` with a non-array, ``between`` with a non-pair, …). Returns
    the parsed predicate tuples on success.
    """
    if not isinstance(condition, list) or not condition:
        raise InvalidConditionError("condition must be a non-empty list of predicates")
    parsed: list[dict[str, Any]] = []
    for index, item in enumerate(condition):
        if not isinstance(item, dict) or set(item) != {"field", "op", "value"}:
            raise InvalidConditionError(
                f"condition[{index}] must be exactly {{field, op, value}}"
            )
        field, op, value = item["field"], item["op"], item["value"]
        if not isinstance(field, str) or not field:
            raise InvalidConditionError(
                f"condition[{index}].field must be a non-empty string"
            )
        if not is_known_field(field):
            raise InvalidConditionError(
                f"condition[{index}] references unknown field '{field}'"
            )
        if op not in OPERATORS:
            raise InvalidConditionError(
                f"condition[{index}] on field '{field}': op '{op}' is not one of "
                "eq, in, between, gt, gte, lt, lte"
            )
        if op == "in":
            if not isinstance(value, list) or not value:
                raise InvalidConditionError(
                    f"condition[{index}] on field '{field}': in requires a "
                    "non-empty array"
                )
            for candidate in value:
                if not _scalar_fits(field, candidate):
                    raise InvalidConditionError(
                        f"condition[{index}] on field '{field}': an in value "
                        "does not fit the field type"
                    )
        elif op == "between":
            if field not in _ORDERED_FIELDS:
                raise InvalidConditionError(
                    f"condition[{index}] on field '{field}': between applies to "
                    "siteCount and the requested-date fields only"
                )
            if not isinstance(value, list) or len(value) != 2:
                raise InvalidConditionError(
                    f"condition[{index}] on field '{field}': between requires a "
                    "[min, max] pair"
                )
            for bound in value:
                if not _comparison_fits(field, bound):
                    raise InvalidConditionError(
                        f"condition[{index}] on field '{field}': between bounds "
                        "do not fit the field type"
                    )
        elif op in ("gt", "gte", "lt", "lte"):
            if not _comparison_fits(field, value):
                raise InvalidConditionError(
                    f"condition[{index}] on field '{field}': op '{op}' requires "
                    "a value of the field's ordered type (integer for siteCount, "
                    "date-time for the requested dates)"
                )
        else:  # eq
            if not _scalar_fits(field, value):
                raise InvalidConditionError(
                    f"condition[{index}] on field '{field}': eq value does not "
                    "fit the field type"
                )
        parsed.append({"field": field, "op": op, "value": value})
    return tuple(parsed)
