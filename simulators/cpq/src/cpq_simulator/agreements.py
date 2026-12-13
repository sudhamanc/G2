"""The TMF651 Agreement read surface's pure domain helpers (design › Handlers;
add-intake-routing-and-agreement task 6.1).

The CPQ simulator stands in for the external agreement system by exposing a
TMF651-conformant Agreement read surface. This module holds the **pure** pieces
— the TMF630 resource serialization and the ``fields=`` allow-lists — so the
router stays thin. The agreement surface and the admin-JWT control surface are
**independently authenticated** (threat-model D15 / build-verification point 5):
the read surface uses the ``agreementApiKey`` scheme (``X-Api-Key``), the
control API the admin JWT; neither falls through to the other.
"""

from __future__ import annotations

from typing import Any

from cpq_simulator import config

__all__ = [
    "AGREEMENT_FIELDS_ALLOWLIST",
    "AGREEMENT_REQUIRED_FIELDS",
    "agreement_resource",
]

# -- fields= selection (allow-lists incl. nested members) ----------------------

#: ``agreementPeriod`` (TMF651 v4.0.0 ``TimePeriod``) nested members.
_AGREEMENT_PERIOD_PROPS = frozenset({"startDateTime", "endDateTime"})

#: ``engagedParty`` (TMF651 v4.0.0 ``RelatedParty``) nested members.
_ENGAGED_PARTY_PROPS = frozenset(
    {"id", "href", "name", "role", "@type", "@referredType"}
)

#: ``agreementItem`` (with the Galaxy contracted-value extensions) nested
#: members. ``productSpecification``/``quantity``/``productCharacteristic``/
#: ``price`` are Galaxy extensions (the contract declares them via
#: ``@schemaLocation``); ``termOrCondition`` is TMF651 v4.0.0.
_AGREEMENT_ITEM_PROPS = frozenset(
    {
        "id",
        "name",
        "description",
        "productSpecification",
        "quantity",
        "productCharacteristic",
        "price",
        "termOrCondition",
    }
)

#: The ``fields=`` allow-list (contract › AgreementFields: every attribute
#: incl. nested ``agreementItem``/``engagedParty``/``agreementPeriod`` members;
#: an unknown attribute is rejected with a TMF 400). ``None`` = whole value.
AGREEMENT_FIELDS_ALLOWLIST: dict[str, frozenset[str] | None] = {
    "id": None,
    "href": None,
    "@type": None,
    "@baseType": None,
    "@schemaLocation": None,
    "name": None,
    "description": None,
    "agreementType": None,
    "status": None,
    "agreementPeriod": _AGREEMENT_PERIOD_PROPS,
    "engagedParty": _ENGAGED_PARTY_PROPS,
    "agreementItem": _AGREEMENT_ITEM_PROPS,
}

#: The fields a ``fields=`` projection always keeps (contract ``Agreement.
#: required`` — id/@type/name/status — plus the TMF630 identity ``href``), so a
#: projection can never produce a schema-violating body (TEST-CPQ-1).
AGREEMENT_REQUIRED_FIELDS: tuple[str, ...] = ("id", "href", "@type", "name", "status")


def agreement_resource(item: dict[str, Any]) -> dict[str, Any]:
    """The TMF630 resource shape (contract › Agreement) for a stored agreement
    item. Only the TMF651 fields are projected — the storage keys (``pk``/
    ``sk``/``entity``/timestamps) never leak into the body."""
    agreement_id = str(item["id"])
    return {
        "id": agreement_id,
        "href": f"{config.AGREEMENT_BASE_PATH}/agreement/{agreement_id}",
        "@type": "Agreement",
        "name": item.get("name"),
        "description": item.get("description"),
        "agreementType": item.get("agreementType"),
        "status": item.get("status"),
        "agreementPeriod": item.get("agreementPeriod"),
        "engagedParty": item.get("engagedParty"),
        "agreementItem": item.get("agreementItem"),
    }
