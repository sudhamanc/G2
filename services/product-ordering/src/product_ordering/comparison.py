"""Shared comparison primitives (pure, dependency-free).

One implementation of the number / date-time / equality / ordering helpers
used by both the routing predicate library (:mod:`product_ordering.routing`)
and the contracted-value validation (:mod:`product_ordering.validation`).

RC-IA-5: a single source of truth so the accept-vs-reject comparison code
cannot drift between the two modules (the design positions the comparison
code as "one shared pure, dependency-free" library). RC-IA-3's fail-closed
awareness handling therefore lands in one place.

**Fail-closed awareness handling (RC-IA-3):** an offset-aware vs
offset-naive date-time pair is *incomparable* — comparing them with ``<``
would raise ``TypeError: can't compare offset-naive and offset-aware
datetimes``, which would surface as an unhandled 500 on the intake path and
break both modules' documented fail-closed contract (a routing predicate
that cannot be compared does not match; a validation comparison that cannot
be made is a violation — never a silent pass). ``compare`` returns ``None``
and ``equals`` returns ``False`` for such a pair.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

__all__ = [
    "as_datetime",
    "compare",
    "equals",
    "is_number",
    "order_item_digest",
    "place_code_set",
]


def is_number(value: object) -> bool:
    """A finite JSON number (booleans are not numbers)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def as_datetime(value: Any) -> datetime | None:
    """Parse an ISO 8601 date-time string; None when it is not one."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _awareness_mismatch(left: datetime, right: datetime) -> bool:
    """True when one datetime is offset-aware and the other offset-naive."""
    return (left.tzinfo is None) != (right.tzinfo is None)


def equals(left: Any, right: Any) -> bool:
    """Type-aware equality: booleans never equal numbers, date-time strings
    compare by parsed instant, everything else by ``==``. An awareness-
    mismatched date-time pair is **not** equal (fail closed — RC-IA-3)."""
    if isinstance(left, bool) or isinstance(right, bool):
        return (
            isinstance(left, bool) and isinstance(right, bool) and bool(left == right)
        )
    if is_number(left) and is_number(right):
        return bool(left == right)
    if isinstance(left, str) and isinstance(right, str):
        left_dt = as_datetime(left)
        right_dt = as_datetime(right)
        if left_dt is not None and right_dt is not None:
            if _awareness_mismatch(left_dt, right_dt):
                return False  # incomparable — fail closed (RC-IA-3)
            return bool(left_dt == right_dt)
        return left == right
    return False


def compare(left: Any, right: Any) -> int | None:
    """``-1``/``0``/``1`` for ordered values (numbers and date-times);
    ``None`` when the pair is not comparable (the caller fails closed — a
    routing predicate does not match, a validation comparison is a
    violation). An awareness-mismatched date-time pair is incomparable
    (RC-IA-3): ordering offset-naive against offset-aware datetimes would
    raise ``TypeError``, so it is treated as not comparable, never a crash."""
    if is_number(left) and is_number(right):
        return -1 if left < right else (1 if left > right else 0)
    if isinstance(left, str) and isinstance(right, str):
        left_dt = as_datetime(left)
        right_dt = as_datetime(right)
        if left_dt is not None and right_dt is not None:
            if _awareness_mismatch(left_dt, right_dt):
                return None  # incomparable — fail closed (RC-IA-3)
            return -1 if left_dt < right_dt else (1 if left_dt > right_dt else 0)
    return None


# --------------------------------------------------------------------------
# Umbrella-revision ordered-scope comparison (design › Workflows ›
# umbrella-revision path check — task 3.5; pure, dependency-free)
# --------------------------------------------------------------------------


def _canonical_json(value: Any) -> str:
    """A stable, key-sorted JSON rendering of any JSON value."""
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        )
    except (TypeError, ValueError):
        return json.dumps(str(value), ensure_ascii=True)


def _canonical_characteristics(raw: Any) -> list[str]:
    """The sorted characteristic name/value pairs of an item product.

    Only the name/value pairs are part of the digest (``valueType`` and any
    other detail are excluded); duplicate names are preserved and ordered by
    their canonical value.
    """
    pairs: list[str] = []
    if isinstance(raw, list):
        for characteristic in raw:
            if isinstance(characteristic, Mapping) and isinstance(
                characteristic.get("name"), str
            ):
                pairs.append(
                    _canonical_json(
                        [characteristic["name"], characteristic.get("value")]
                    )
                )
    pairs.sort()
    return pairs


def _canonical_item(item: Mapping[str, Any]) -> str:
    product = item.get("product")
    product_map = product if isinstance(product, Mapping) else {}
    specification = product_map.get("productSpecification")
    specification_map = specification if isinstance(specification, Mapping) else {}
    return _canonical_json(
        {
            "id": item.get("id"),
            "action": item.get("action"),
            "productSpecification": {
                "id": specification_map.get("id"),
                "version": specification_map.get("version"),
            },
            "quantity": item.get("quantity"),
            "productCharacteristic": _canonical_characteristics(
                product_map.get("productCharacteristic")
            ),
        }
    )


def order_item_digest(items: Iterable[Mapping[str, Any]]) -> str:
    """The order-level item digest of an umbrella-revision scope comparison.

    A canonical, sorted, stable digest of each item's ``id``, ``action``,
    product-specification reference (id + version), ``quantity`` and sorted
    ``productCharacteristic`` name/value pairs. Order-level dates, description,
    category and priority are excluded by construction (only the items are
    hashed), so a date-only revision is unaffected.
    """
    canonical_items = sorted(
        _canonical_item(item) for item in items if isinstance(item, Mapping)
    )
    payload = "[" + ",".join(canonical_items) + "]"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def place_code_set(places: Any) -> frozenset[str]:
    """The ``place[].code`` set of an order (design › Workflows ›
    umbrella-revision path check). Non-mapping places and missing/empty codes
    carry no site membership and are ignored."""
    codes: set[str] = set()
    if not isinstance(places, list):
        return frozenset()
    for place in places:
        if not isinstance(place, Mapping):
            continue
        code = place.get("code")
        if isinstance(code, str) and code:
            codes.add(code)
    return frozenset(codes)
