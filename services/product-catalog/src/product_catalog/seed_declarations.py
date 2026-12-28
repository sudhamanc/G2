"""Seed declarations for the product-catalog seed product specification
versions (design › Seed catalogue › Product-catalog seed declarations).

These constants are product-catalog-owned static seed data. The ContentSeed
inserts them directly in final state (no registry call — D9) and migration
``0032`` backfills the already-deployed seed rows; the migration literals are
kept in parity with these constants by
``tests/test_product_catalog_migrations.py``.

Each declaration is normalised (``modifiers`` sorted by modifier code) and
carries one entry per modifier its archetype applies: ``{"modifier": ...,
"value": ...}`` for an enumerated modifier or ``{"modifier": ...,
"minimum": ..., "maximum": ...}`` for the integer modifier.
"""

from __future__ import annotations

from typing import Any, Final

__all__ = [
    "AGREEMENT_DEMO_DECLARATION",
    "EFFECTIVE_DATES_DEMO_DECLARATION",
    "LIFECYCLE_DEMO_DECLARATION",
]

#: ``agreement-demo-bundle`` (``OTT Security + DIA bundle``): archetype
#: ``managed-hardware-service`` applying all eight modifier definitions.
AGREEMENT_DEMO_DECLARATION: Final[dict[str, Any]] = {
    "archetype": "managed-hardware-service",
    "modifiers": [
        {"modifier": "billingModel", "value": "flatRecurring"},
        {"modifier": "buildRequired", "value": "no"},
        {"modifier": "delivery", "value": "onNet"},
        {"modifier": "equipmentOwnership", "value": "rental"},
        {"modifier": "highAvailability", "value": "no"},
        {"modifier": "install", "value": "self"},
        {"modifier": "quantitySeat", "minimum": 1, "maximum": 50},
        {"modifier": "siteBound", "value": "yes"},
    ],
}

#: ``lifecycle-demo-connectivity`` (``Enterprise DIA circuit (legacy)``):
#: archetype ``dedicated-connectivity`` with its six applicable modifiers.
LIFECYCLE_DEMO_DECLARATION: Final[dict[str, Any]] = {
    "archetype": "dedicated-connectivity",
    "modifiers": [
        {"modifier": "billingModel", "value": "flatRecurring"},
        {"modifier": "buildRequired", "value": "no"},
        {"modifier": "delivery", "value": "onNet"},
        {"modifier": "highAvailability", "value": "no"},
        {"modifier": "install", "value": "pro"},
        {"modifier": "siteBound", "value": "yes"},
    ],
}

#: The ``Effective Dates Demo`` seed versions (``dev`` v1/v2 and ``test`` v1):
#: archetype ``pure-service`` with its three applicable modifiers.
EFFECTIVE_DATES_DEMO_DECLARATION: Final[dict[str, Any]] = {
    "archetype": "pure-service",
    "modifiers": [
        {"modifier": "billingModel", "value": "usage"},
        {"modifier": "highAvailability", "value": "no"},
        {"modifier": "quantitySeat", "minimum": 1, "maximum": 10},
    ],
}
