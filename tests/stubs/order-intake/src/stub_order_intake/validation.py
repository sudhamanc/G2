"""Minimal product-order validation (design §7 — enough for ``invalid-payload``).

The first failure produces a TMF ``400`` whose ``message`` names the offending
item (e.g. ``productOrderItem[1].product is required``). This is deliberately
minimal: validation, cancellation acceptance and PONR behaviour belong to the
real product-ordering (change 4); the stub only needs to reject the
invalid-payload template variant and accept everything else.
"""

from __future__ import annotations

from typing import Any

from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = ["validate_product_order"]

#: The TMF622 item actions the stub accepts (contract ``ItemAction``).
_VALID_ACTIONS = frozenset({"add", "modify", "delete", "noChange"})


def _fail(message: str) -> TmfApiError:
    return TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput", message=message)


def validate_product_order(body: Any) -> None:
    """Raise a TMF 400 naming the offending item, or return None when valid.

    Rules (design §7):

    1. ``externalId`` is a non-empty array with ≥ 1 entry carrying a non-empty
       ``id``;
    2. ``productOrderItem[]`` is non-empty and every item carries an ``action``
       in {add, modify, delete, noChange} and a ``product.productSpecification.id``;
    3. ``place[]`` is non-empty.
    """
    if not isinstance(body, dict):
        raise _fail("the request body must be a ProductOrder object")

    # 1. externalId — a non-empty array with a non-empty id.
    external_id = body.get("externalId")
    if not isinstance(external_id, list) or not external_id:
        raise _fail("externalId is required and must be a non-empty array")
    if not any(
        isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry.get("id")
        for entry in external_id
    ):
        raise _fail("externalId must carry at least one entry with a non-empty id")

    # 2. productOrderItem[] — non-empty; each item has an action + product spec id.
    items = body.get("productOrderItem")
    if not isinstance(items, list) or not items:
        raise _fail("productOrderItem is required and must be a non-empty array")
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise _fail(f"productOrderItem[{index}] must be an object")
        action = item.get("action")
        if action not in _VALID_ACTIONS:
            raise _fail(
                f"productOrderItem[{index}].action must be one of add, modify, delete, noChange"
            )
        product = item.get("product")
        if not isinstance(product, dict):
            raise _fail(f"productOrderItem[{index}].product is required")
        spec = product.get("productSpecification")
        if not isinstance(spec, dict) or not spec.get("id"):
            raise _fail(
                f"productOrderItem[{index}].product.productSpecification.id is required"
            )

    # 3. place[] — non-empty.
    place = body.get("place")
    if not isinstance(place, list) or not place:
        raise _fail("place is required and must be a non-empty array")
