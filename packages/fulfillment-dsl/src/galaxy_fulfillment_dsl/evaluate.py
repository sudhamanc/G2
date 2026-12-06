"""Deterministic decomposition rule evaluator (ADR-0007, design › Decomposition rule semantics).

Pure: no clock, randomness or I/O. Values are compared without coercion (the
string ``"500"`` never equals the integer 500; booleans are not numbers) and
numerics with :class:`~decimal.Decimal`. A predicate whose characteristic is
absent from the item does not hold. Targets are returned in declared order; a
``perSite`` target yields one result per site in the order the sites are given.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from galaxy_fulfillment_dsl.conditions import (
    Predicate,
    is_number,
    to_decimal,
)

__all__ = [
    "MAX_CHARACTERISTICS",
    "MAX_EVAL_SITES",
    "EvaluationInput",
    "EvaluationResult",
    "InvalidEvaluationInputError",
    "InvalidMappingError",
    "ResultItem",
    "Rule",
    "RuleTarget",
    "check_mappings",
    "evaluate",
    "predicate_holds",
    "validate_evaluation_input",
]

MAX_CHARACTERISTICS = 100
MAX_EVAL_SITES = 100
MAX_STRING_VALUE = 256
_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{0,63}$")
_SITE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

type Outcome = Literal["MATCHED", "NO_APPLICABLE_RULE", "NO_ACTIVE_RULE"]


class InvalidEvaluationInputError(ValueError):
    """Over-limit or malformed evaluation input (maps to ``400 InvalidInput``)."""


class InvalidMappingError(ValueError):
    """A characteristic mapping names an undeclared characteristic (``InvalidMapping``)."""


@dataclass(frozen=True)
class RuleTarget:
    spec_id: str
    service_role: str
    multiplicity: Literal["perItem", "perSite"]
    #: ``(from, to)`` pairs: product characteristic → service characteristic.
    mappings: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Rule:
    id: str
    version_number: int
    condition: tuple[Predicate, ...]
    targets: tuple[RuleTarget, ...]


@dataclass(frozen=True)
class EvaluationInput:
    characteristics: Mapping[str, Any] = field(default_factory=dict)
    sites: tuple[str, ...] = ()


@dataclass(frozen=True)
class ResultItem:
    spec_id: str
    service_role: str
    multiplicity: str
    site_id: str | None
    characteristics: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "serviceSpecificationId": self.spec_id,
            "serviceRole": self.service_role,
            "multiplicity": self.multiplicity,
            "siteId": self.site_id,
            "characteristics": self.characteristics,
        }


@dataclass(frozen=True)
class EvaluationResult:
    outcome: Outcome
    rule_id: str | None = None
    rule_version_number: int | None = None
    results: tuple[ResultItem, ...] = ()


def validate_evaluation_input(
    characteristics: object, sites: object
) -> EvaluationInput:
    """Enforce the TM-SC-2 bounds before any work (raises on violation)."""
    chars = {} if characteristics is None else characteristics
    if not isinstance(chars, dict) or len(chars) > MAX_CHARACTERISTICS:
        raise InvalidEvaluationInputError(
            f"characteristics must be an object with at most {MAX_CHARACTERISTICS} entries"
        )
    for name, value in chars.items():
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise InvalidEvaluationInputError("A characteristic name is invalid")
        if isinstance(value, str):
            if len(value) > MAX_STRING_VALUE:
                raise InvalidEvaluationInputError(
                    f"Characteristic '{name}': strings are limited to {MAX_STRING_VALUE} characters"
                )
        elif not (isinstance(value, bool) or is_number(value)):
            raise InvalidEvaluationInputError(
                f"Characteristic '{name}' must be a string, number or boolean"
            )
    site_list = () if sites is None else sites
    if not isinstance(site_list, (list, tuple)) or len(site_list) > MAX_EVAL_SITES:
        raise InvalidEvaluationInputError(
            f"sites must be a list of at most {MAX_EVAL_SITES} ids"
        )
    for site in site_list:
        if not isinstance(site, str) or not _SITE_RE.match(site):
            raise InvalidEvaluationInputError("A site id is invalid")
    if len(set(site_list)) != len(site_list):
        raise InvalidEvaluationInputError("Site ids must be unique")
    return EvaluationInput(dict(chars), tuple(site_list))


def check_mappings(
    mappings: Sequence[tuple[str, str]],
    source_declared: Collection[str],
    target_declared: Collection[str],
) -> None:
    """Every ``from`` must be a product characteristic and every ``to`` a target one."""
    for source, target in mappings:
        if source not in source_declared:
            raise InvalidMappingError(
                f"Mapping source '{source}' is not declared by the product specification version"
            )
        if target not in target_declared:
            raise InvalidMappingError(
                f"Mapping target '{target}' is not declared by the service specification"
            )


def _equal(predicate_value: Any, item_value: Any) -> bool:
    if isinstance(predicate_value, bool):
        return isinstance(item_value, bool) and predicate_value == item_value
    if isinstance(predicate_value, str):
        return isinstance(item_value, str) and predicate_value == item_value
    return is_number(item_value) and to_decimal(predicate_value) == to_decimal(
        item_value
    )


def predicate_holds(predicate: Predicate, characteristics: Mapping[str, Any]) -> bool:
    """Whether one predicate holds; an absent characteristic never holds."""
    if predicate.characteristic not in characteristics:
        return False
    value = characteristics[predicate.characteristic]
    if predicate.op == "eq":
        return _equal(predicate.value, value)
    if predicate.op == "in":
        return any(_equal(candidate, value) for candidate in predicate.value)
    if not is_number(value):
        return False
    low, high = predicate.value
    return to_decimal(low) <= to_decimal(value) <= to_decimal(high)


def evaluate(rule: Rule | None, item: EvaluationInput) -> EvaluationResult:
    """Evaluate the (single) active rule of a product specification version."""
    if rule is None:
        return EvaluationResult("NO_ACTIVE_RULE")
    if not all(predicate_holds(p, item.characteristics) for p in rule.condition):
        return EvaluationResult("NO_APPLICABLE_RULE", rule.id, rule.version_number)
    results: list[ResultItem] = []
    for target in rule.targets:
        mapped = {
            to: item.characteristics[source]
            for source, to in target.mappings
            if source in item.characteristics
        }
        sites: tuple[str | None, ...] = (
            item.sites if target.multiplicity == "perSite" else (None,)
        )
        results.extend(
            ResultItem(
                target.spec_id,
                target.service_role,
                target.multiplicity,
                site,
                dict(mapped),
            )
            for site in sites
        )
    return EvaluationResult("MATCHED", rule.id, rule.version_number, tuple(results))
