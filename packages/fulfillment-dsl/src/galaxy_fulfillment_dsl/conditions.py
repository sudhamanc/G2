"""Decomposition rule conditions (ADR-0007): restricted typed predicates.

A condition is data: an optional list of ≤ 20 predicates ``{characteristic, op,
value}`` combined with implicit AND, one per characteristic. ``op`` is ``eq``
(scalar), ``in`` (1..50 scalars) or ``between`` (``{min, max}`` inclusive,
numeric only, ``min ≤ max``). No expressions, no OR, no coercion.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

__all__ = [
    "MAX_IN_VALUES",
    "MAX_PREDICATES",
    "InvalidConditionError",
    "Predicate",
    "is_number",
    "load_condition",
    "parse_condition",
    "to_decimal",
]

MAX_PREDICATES = 20
MAX_IN_VALUES = 50

type Scalar = str | int | float | bool
type Op = Literal["eq", "in", "between"]


class InvalidConditionError(ValueError):
    """A predicate is invalid (maps to ``400 InvalidCondition`` naming it)."""

    def __init__(self, message: str, characteristic: str | None = None) -> None:
        super().__init__(message)
        self.characteristic = characteristic


@dataclass(frozen=True)
class Predicate:
    characteristic: str
    op: Op
    #: ``eq``: a scalar; ``in``: a tuple of scalars; ``between``: ``(min, max)``.
    value: Any

    def to_dict(self) -> dict[str, Any]:
        if self.op == "in":
            value: Any = list(self.value)
        elif self.op == "between":
            value = {"min": self.value[0], "max": self.value[1]}
        else:
            value = self.value
        return {"characteristic": self.characteristic, "op": self.op, "value": value}


def is_number(value: object) -> bool:
    """A finite JSON number (booleans are not numbers)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return not (isinstance(value, float) and not math.isfinite(value))


def to_decimal(value: float) -> Decimal:
    return Decimal(str(value))


def _is_scalar(value: object) -> bool:
    return isinstance(value, (str, bool)) or is_number(value)


def _fits(value_type: str, value: object) -> bool:
    if value_type == "string":
        return isinstance(value, str)
    if value_type == "boolean":
        return isinstance(value, bool)
    if value_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if value_type == "decimal":
        return is_number(value)
    return False


def _parse_value(op: str, value: object, name: str, value_type: str | None) -> Any:
    if op == "eq":
        ok = _is_scalar(value) if value_type is None else _fits(value_type, value)
        if not ok:
            raise InvalidConditionError(
                f"Predicate on '{name}': eq value does not fit the characteristic type",
                name,
            )
        return value
    if op == "in":
        if not isinstance(value, list) or not 1 <= len(value) <= MAX_IN_VALUES:
            raise InvalidConditionError(
                f"Predicate on '{name}': in requires 1..{MAX_IN_VALUES} values", name
            )
        for item in value:
            ok = _is_scalar(item) if value_type is None else _fits(value_type, item)
            if not ok:
                raise InvalidConditionError(
                    f"Predicate on '{name}': an in value does not fit the characteristic type",
                    name,
                )
        if value_type == "boolean":
            raise InvalidConditionError(
                f"Predicate on '{name}': boolean supports eq only", name
            )
        return tuple(value)
    # between
    if value_type in ("string", "boolean"):
        raise InvalidConditionError(
            f"Predicate on '{name}': between applies to numeric characteristics only",
            name,
        )
    if not isinstance(value, dict) or set(value) != {"min", "max"}:
        raise InvalidConditionError(
            f"Predicate on '{name}': between requires exactly {{min, max}}", name
        )
    low, high = value["min"], value["max"]
    if not (is_number(low) and is_number(high)):
        raise InvalidConditionError(
            f"Predicate on '{name}': between bounds must be numbers", name
        )
    if to_decimal(low) > to_decimal(high):
        raise InvalidConditionError(
            f"Predicate on '{name}': between requires min <= max", name
        )
    return (low, high)


def _build(raw: object, declared: Mapping[str, str] | None) -> tuple[Predicate, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise InvalidConditionError("condition must be a list of predicates")
    if len(raw) > MAX_PREDICATES:
        raise InvalidConditionError(
            f"A condition may have at most {MAX_PREDICATES} predicates"
        )
    out: list[Predicate] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict) or set(item) != {"characteristic", "op", "value"}:
            raise InvalidConditionError(
                "A predicate must be {characteristic, op, value}"
            )
        name, op = item["characteristic"], item["op"]
        if not isinstance(name, str) or not name:
            raise InvalidConditionError(
                "Predicate characteristic must be a non-empty string"
            )
        if op not in ("eq", "in", "between"):
            raise InvalidConditionError(
                f"Predicate on '{name}': op must be eq, in or between", name
            )
        if name in seen:
            raise InvalidConditionError(
                f"Characteristic '{name}' has more than one predicate", name
            )
        seen.add(name)
        value_type: str | None = None
        if declared is not None:
            if name not in declared:
                raise InvalidConditionError(
                    f"Characteristic '{name}' is not declared by the product specification version",
                    name,
                )
            value_type = declared[name]
        out.append(
            Predicate(name, op, _parse_value(op, item["value"], name, value_type))
        )
    return tuple(out)


def parse_condition(raw: object, declared: Mapping[str, str]) -> tuple[Predicate, ...]:
    """Parse and type-check a condition against ``declared`` (name → valueType).

    Raises :class:`InvalidConditionError` naming the offending characteristic.
    """
    return _build(raw, declared)


def load_condition(raw: object) -> tuple[Predicate, ...]:
    """Structural parse of a stored condition (no declared-type check)."""
    return _build(raw, None)
