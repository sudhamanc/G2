"""The seeded simulator state (design §4): templates, scenarios, default config.

Get-or-create by ``pk`` — an existing item is **never overwritten**, so a
redeploy (or a ``POST /seed``) cannot wipe an operator's configuration.
``POST /reset`` clears the submission history and restores the config to these
seeded defaults.

The walking-skeleton template set is the "OTT Security + DIA bundle"
(design §4): the three-site happy order, the invalid-payload variant (one
``productOrderItem`` omits ``product`` — trips the stub's minimal validation)
and the revision shape (``action: modify`` + an ``orderRelationship`` carrying
``{{relatedOrderId}}``). Cancellation needs no template (built in code from
``relatedOrderId``, design §3.4).

The project-hierarchy templates (``tpl-umbrella-order`` and ``tpl-child-order``,
``add-project-hierarchy-model`` task 5.1) are demonstration data for the
release-driven hierarchy — baseline §0: the requirement is the platform's
behaviour.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Any

from cpq_simulator.domain import SCENARIO_SCRIPTS
from cpq_simulator.store import CpqSimulatorStore

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_CONFIG",
    "SEED_TEMPLATES",
    "SeedSummary",
    "lambda_handler",
    "seed_all",
]

#: The CFN physical id for the seed custom resource (stable across
#: Create/Update; Delete echoes it back).
SEED_PHYSICAL_RESOURCE_ID = "cpq-simulator-seed"

#: The seeded default run configuration (design › Migration Plan step 2:
#: scenario ``happy``, sync channel, ``targetUrl`` null — the fail-safe
#: default; submissions are rejected ``TargetNotConfigured`` until an operator
#: points them).
DEFAULT_CONFIG: dict[str, Any] = {
    "scenario": "happy",
    "seed": "demo-seed-1",
    "latencyMs": None,
    "failureRate": None,
    "readTimeoutMs": 10000,
    "retryPolicy": {
        "maxAttempts": 3,
        "initialIntervalMs": 500,
        "backoffCoefficient": 2.0,
        "maxIntervalMs": 5000,
    },
    "targetUrl": None,
    "channel": {"mode": "sync"},
}


def _product(name: str, spec_id: str, bandwidth: int) -> dict[str, Any]:
    return {
        "@type": "Product",
        "name": name,
        "productSpecification": {
            "id": spec_id,
            "version": "1",
            "@type": "ProductSpecificationRef",
        },
        "productCharacteristic": [
            {"name": "bandwidthMbps", "valueType": "integer", "value": bandwidth},
            {"name": "ottSecurity", "valueType": "boolean", "value": True},
        ],
    }


def _place(name: str, code: str) -> dict[str, Any]:
    return {"@type": "GeographicSite", "name": name, "code": code, "status": "active"}


# -- agreement-path demo data (add-intake-routing-and-agreement, tasks 6.2/6.3) --

#: The demo customer the agreement-path templates and agreements share (design
#: › Test design hooks: ``agr-3`` names ``cust-1``; the agreement-path order's
#: customer is a party to ``agr-1``). Recorded on the board as a build decision.
AGREEMENT_DEMO_CUSTOMER_ID = "cust-1"

#: The product specification the agreement-path templates + agreements reference
#: (design › Test design hooks: the catalog-validation seed). This is the
#: deterministic UUIDv5 id of the catalog-validation seed —
#: ``product_catalog.seed.DEMO_PRODUCT_SPEC_ID`` (``uuid5`` of the seed
#: namespace + ``"product-spec:agreement-demo-bundle"``) — which the
#: product-catalog ContentSeed creates **active** at version 1 with the
#: ``bandwidthMbps`` / ``ottSecurity`` characteristics the templates submit.
#: The platform's catalog client resolves spec ids as UUIDs, so the templates
#: must reference the seeded UUID, not a slug (deploy-2). Keep in sync with
#: ``services/product-catalog/src/product_catalog/seed.py``.
AGREEMENT_DEMO_PRODUCT_SPEC_ID = "2649e528-4c24-5fdf-a6b7-995c8d204650"

#: The lifecycle-demo product specification the ``retired-*`` templates cite
#: (change allow-retired-versions-for-lifecycle-orders › LLD §6.2): the
#: deterministic UUIDv5 id of the catalog's lifecycle-demo seed —
#: ``product_catalog.seed.LIFECYCLE_DEMO_PRODUCT_SPEC_ID`` (``uuid5`` of the
#: seed namespace + ``"product-spec:lifecycle-demo-connectivity"``) — created
#: **active** at version 1 with the single required ``bandwidthMbps`` integer
#: characteristic (10–1000). The demo runbook retires it through the delivered
#: TMF620 transition before the ``retired-*`` legs run. Keep in sync with
#: ``services/product-catalog/src/product_catalog/seed.py``.
LIFECYCLE_DEMO_PRODUCT_SPEC_ID = "ee2ff0aa-fe4d-5c52-a316-25bac14436df"


def _lifecycle_product(bandwidth: int = 1000) -> dict[str, Any]:
    """A product on the lifecycle-demo spec — the spec's only characteristic
    is ``bandwidthMbps`` (integer, required, 10–1000; the templates submit
    1000, valid)."""
    return {
        "@type": "Product",
        "name": "Enterprise DIA circuit (legacy)",
        "productSpecification": {
            "id": LIFECYCLE_DEMO_PRODUCT_SPEC_ID,
            "version": "1",
            "@type": "ProductSpecificationRef",
        },
        "productCharacteristic": [
            {"name": "bandwidthMbps", "valueType": "integer", "value": bandwidth},
        ],
    }


def _lifecycle_order(
    template_id: str,
    name: str,
    description: str,
    *,
    action: str,
    revision: bool = False,
    entry_id: str | None = None,
) -> dict[str, Any]:
    """One lifecycle-demo template: the delivered template shape (``
    {{externalId}}`` external id, Site A / ``site-a``, customer ``customer-a``
    "Acme Enterprises", ``ba-acme``, the delivered templates' requested dates)
    with an item citing ``LIFECYCLE_DEMO_PRODUCT_SPEC_ID`` (``bandwidthMbps:
    1000``) under the given ``action``; the two revision templates carry the
    ``supplements`` ``orderRelationship`` with ``{{relatedOrderId}}``.

    ``entry_id`` (the m-2077/m-2287 template update — the installed-base
    lifecycle validation on every ``modify``/``delete`` item) attaches the
    ``installedBaseReference`` (the Galaxy extension — contract ›
    ProductOrderItemCreate; the same shape as ``_installed_base_change_order``)
    naming that installed-base entry + inventory type ``service``. The
    ``add``-action templates carry **no** reference (``add``/``noChange`` items
    skip the validation — the contract requires the reference on lifecycle
    actions only)."""
    item: dict[str, Any] = {
        "id": "1",
        "action": action,
        "quantity": 1,
        "product": _lifecycle_product(),
    }
    if entry_id is not None:
        item["installedBaseReference"] = {
            "id": entry_id,
            "inventoryType": "service",
        }
    product_order: dict[str, Any] = {
        "@type": "ProductOrder",
        "category": "enterprise",
        "externalId": [
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": "{{externalId}}",
            }
        ],
        "productOrderItem": [item],
        "place": [_place("Site A", "site-a")],
        "relatedParty": [
            {
                "role": "customer",
                "partyOrPartyRole": {
                    "@type": "PartyRef",
                    "id": "customer-a",
                    "name": "Acme Enterprises",
                },
            }
        ],
        "billingAccount": {"@type": "BillingAccountRef", "id": "ba-acme"},
        "requestedStartDate": "2026-12-15T00:00:00Z",
        "requestedCompletionDate": "2027-01-15T00:00:00Z",
    }
    if revision:
        product_order["orderRelationship"] = [
            {"id": "{{relatedOrderId}}", "relationshipType": "supplements"}
        ]
    return {
        "id": template_id,
        "name": name,
        "description": description,
        "productOrder": product_order,
    }


# -- installed-base lifecycle change-order demo data
# (add-installed-base-read-and-adopt, task 6.4) ------------------------------

#: The installed-base entry ids the demo seeds into the inventory simulator
#: (design › Test design hooks: ``svc-seed-0001`` — the active lifecycle-accept
#: target for ``cust-1``/``site-1``; the terminated entry for the 400-state
#: scenario). The inventory simulator's seed control
#: (``POST /_sim/inventory/seed``) holds these ids. The active entry is the
#: reference the ``tpl-lifecycle-change-*`` templates AND the ``retired-*``
#: modify/delete templates cite (m-2077/m-2287 — the installed-base lifecycle
#: validation requires a reference on every ``modify``/``delete`` item).
DEMO_INSTALLED_BASE_ACTIVE_ENTRY_ID = "svc-seed-0001"
DEMO_INSTALLED_BASE_TERMINATED_ENTRY_ID = "svc-seed-terminated-0001"


def _installed_base_change_order(
    template_id: str,
    name: str,
    description: str,
    *,
    action: str,
    entry_id: str,
    inventory_type: str = "service",
) -> dict[str, Any]:
    """One lifecycle change-order demo template: the delivered template shape
    with an item under the given lifecycle ``action`` carrying the
    ``installedBaseReference`` (the Galaxy extension — contract ›
    ProductOrderItemCreate; the platform reads the entry live by id at intake
    and records the validated reference). The same ``externalId``/
    ``Idempotency-Key`` identity rides the sync and async channels (the
    delivered ``{{externalId}}`` placeholder)."""
    product_order: dict[str, Any] = {
        "@type": "ProductOrder",
        "category": "enterprise",
        "externalId": [
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": "{{externalId}}",
            }
        ],
        "productOrderItem": [
            {
                "id": "1",
                "action": action,
                "quantity": 1,
                "product": _lifecycle_product(),
                "installedBaseReference": {
                    "id": entry_id,
                    "inventoryType": inventory_type,
                },
            }
        ],
        "place": [_place("Site A", "site-a")],
        "relatedParty": [
            {
                "role": "customer",
                "partyOrPartyRole": {
                    "@type": "PartyRef",
                    "id": "customer-a",
                    "name": "Acme Enterprises",
                },
            }
        ],
        "billingAccount": {"@type": "BillingAccountRef", "id": "ba-acme"},
        "requestedStartDate": "2026-12-15T00:00:00Z",
        "requestedCompletionDate": "2027-01-15T00:00:00Z",
    }
    return {
        "id": template_id,
        "name": name,
        "description": description,
        "productOrder": product_order,
    }


def _migration_adoption_payload(count: int = 50) -> dict[str, Any]:
    """The migration adoption payload for the demo story (design › Demo
    story): ``count`` existing service entries for the demo customers,
    submitted as ONE adoptionBatch — per-entry results, no product order,
    service order, orchestration plan or fulfillment instruction."""
    entries: list[dict[str, Any]] = []
    for index in range(count):
        entries.append(
            {
                "@type": "AdoptionEntry",
                "inventoryType": "service",
                "customerId": f"cust-{(index % 5) + 1}",
                "siteId": f"site-{index + 1}",
                "inventory": {
                    "@type": "ServiceInventoryInput",
                    "serviceSpecification": {
                        "id": f"7d2e3f4a-0000-4000-8000-{index + 1:012d}",
                        "version": "1",
                    },
                },
            }
        )
    return {"@type": "AdoptionBatch", "entries": entries}


def _agreement_reference(agreement_id: str) -> dict[str, str]:
    """The TMF651 ``agreementReference`` extension on an agreement-path order
    (contract › AgreementReference; the platform resolves by ``id`` only — the
    ``href`` is never fetched, threat-model T-4)."""
    return {
        "id": agreement_id,
        "href": f"/tmf-api/agreementManagement/v5/agreement/{agreement_id}",
        "@type": "AgreementRef",
    }


def _agreement_period() -> dict[str, str]:
    return {
        "startDateTime": "2026-01-01T00:00:00Z",
        "endDateTime": "2027-06-30T00:00:00Z",
    }


def _engaged_party() -> list[dict[str, Any]]:
    return [
        {
            "id": AGREEMENT_DEMO_CUSTOMER_ID,
            "name": "Acme Enterprises",
            "role": "buyer",
            "@type": "RelatedParty",
            "@referredType": "Organization",
        }
    ]


# -- project-hierarchy order templates (add-project-hierarchy-model, task 5.1) --
# Demonstration mechanism only (baseline §0 — the requirement is the platform's
# behaviour): ``tpl-umbrella-order`` is an agreement-path umbrella order
# carrying the TMF651 agreement reference only (no parent-order or project
# reference, three sites); ``tpl-child-order`` carries the parent-order,
# agreement and project references and names the released site ``site-a``.

#: The umbrella-order template id (agreement path, agreement reference only,
#: multi-site — accepted as the project's umbrella order).
HIERARCHY_UMBRELLA_TEMPLATE_ID = "tpl-umbrella-order"

#: The child-order template id (parent + agreement + project references,
#: naming the released site ``site-a``).
HIERARCHY_CHILD_TEMPLATE_ID = "tpl-child-order"

#: The fixed demo project id the child template names. The project is created
#: when the umbrella order is accepted (project-management generates its id),
#: so a demo or test points this at the project it created (the template-row
#: update precedent, board m-0281).
HIERARCHY_DEMO_PROJECT_ID = "b1c2d3e4-0000-4000-8000-000000000001"

#: The demo site the child template names — one of the umbrella template's
#: sites; it must be released before the child order is accepted.
HIERARCHY_DEMO_SITE_CODE = "site-a"


def _hierarchy_order(
    template_id: str,
    name: str,
    description: str,
    *,
    places: list[dict[str, Any]],
    quantity: int,
    parent_order_id: str | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    """One project-hierarchy demo template: the delivered agreement-path shape
    (``{{externalId}}``, agreement ``agr-1`` for the demo customer ``cust-1``,
    the seeded demo product spec, ``ba-acme``) with the given ``places``; a
    child template adds the parent-order and project references (the parent id
    is the builder's ``{{relatedOrderId}}`` placeholder — the umbrella order
    the trigger names)."""
    order: dict[str, Any] = {
        "@type": "ProductOrder",
        "category": "enterprise",
        "externalId": [
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": "{{externalId}}",
            }
        ],
        "agreementReference": _agreement_reference("agr-1"),
        "productOrderItem": [
            {
                "id": "1",
                "action": "add",
                "quantity": quantity,
                "product": _product(
                    "OTT Security + DIA bundle",
                    AGREEMENT_DEMO_PRODUCT_SPEC_ID,
                    1000,
                ),
            }
        ],
        "place": places,
        "relatedParty": [
            {
                "role": "customer",
                "partyOrPartyRole": {
                    "@type": "PartyRef",
                    "id": AGREEMENT_DEMO_CUSTOMER_ID,
                    "name": "Acme Enterprises",
                },
            }
        ],
        "billingAccount": {"@type": "BillingAccountRef", "id": "ba-acme"},
        "requestedStartDate": "2027-05-15T00:00:00Z",
        "requestedCompletionDate": "2027-06-15T00:00:00Z",
    }
    if parent_order_id is not None:
        order["parentOrderReference"] = {
            "@type": "ProductOrderRef",
            "id": parent_order_id,
        }
    if project_id is not None:
        order["projectReference"] = {
            "@type": "CustomerProjectRef",
            "id": project_id,
        }
    return {
        "id": template_id,
        "name": name,
        "description": description,
        "productOrder": order,
    }


#: The three seeded templates (design §4). ``{{externalId}}`` and
#: ``{{relatedOrderId}}`` are the builder's placeholders (substituted
#: structurally at submission time, design §3.4). The ``relatedParty``
#: customer id is a **registered party-account customer external id**
#: (``customer-a`` — the party simulator's seeded customer, aligned with the
#: identity-access demo keys), so downstream customer-reference resolution
#: (project-management design D12) resolves instead of dead-lettering.
SEED_TEMPLATES: dict[str, dict[str, Any]] = {
    "tpl-ott-dia-3site": {
        "id": "tpl-ott-dia-3site",
        "name": "OTT Security + DIA bundle — three sites",
        "description": "Happy-path three-site enterprise bundle.",
        "productOrder": {
            "@type": "ProductOrder",
            "category": "enterprise",
            "externalId": [
                {
                    "@type": "ExternalIdentifier",
                    "owner": "cpq-simulator",
                    "externalIdentifierType": "ProductOrder",
                    "id": "{{externalId}}",
                }
            ],
            "productOrderItem": [
                {
                    "id": "1",
                    "action": "add",
                    "quantity": 3,
                    "product": _product(
                        "OTT Security + DIA bundle", "ps-ott-security-dia", 1000
                    ),
                }
            ],
            "place": [
                _place("Site A", "site-a"),
                _place("Site B", "site-b"),
                _place("Site C", "site-c"),
            ],
            "relatedParty": [
                {
                    "role": "customer",
                    "partyOrPartyRole": {
                        "@type": "PartyRef",
                        "id": "customer-a",
                        "name": "Acme Enterprises",
                    },
                }
            ],
            "billingAccount": {"@type": "BillingAccountRef", "id": "ba-acme"},
            "requestedStartDate": "2026-12-15T00:00:00Z",
            "requestedCompletionDate": "2027-01-15T00:00:00Z",
        },
    },
    "tpl-ott-dia-3site-invalid": {
        "id": "tpl-ott-dia-3site-invalid",
        "name": "OTT Security + DIA bundle — invalid variant",
        "description": "Same shape, but one productOrderItem omits product (trips the target's minimal validation).",
        "productOrder": {
            "@type": "ProductOrder",
            "category": "enterprise",
            "externalId": [
                {
                    "@type": "ExternalIdentifier",
                    "owner": "cpq-simulator",
                    "externalIdentifierType": "ProductOrder",
                    "id": "{{externalId}}",
                }
            ],
            "productOrderItem": [
                {
                    "id": "1",
                    "action": "add",
                    "quantity": 1,
                    "product": _product("DIA circuit", "ps-dia", 100),
                },
                # The offending item: no `product` — the target's minimal
                # validation rejects it naming productOrderItem[1].product.
                {"id": "2", "action": "add", "quantity": 1},
            ],
            "place": [
                _place("Site A", "site-a"),
                _place("Site B", "site-b"),
                _place("Site C", "site-c"),
            ],
            "relatedParty": [
                {
                    "role": "customer",
                    "partyOrPartyRole": {
                        "@type": "PartyRef",
                        "id": "customer-a",
                        "name": "Acme Enterprises",
                    },
                }
            ],
            "billingAccount": {"@type": "BillingAccountRef", "id": "ba-acme"},
            "requestedStartDate": "2026-12-15T00:00:00Z",
            "requestedCompletionDate": "2027-01-15T00:00:00Z",
        },
    },
    "tpl-ott-dia-revision": {
        "id": "tpl-ott-dia-revision",
        "name": "OTT Security + DIA bundle — revision",
        "description": "Amends an in-flight order: action modify, orderRelationship to the related order.",
        "productOrder": {
            "@type": "ProductOrder",
            "category": "enterprise",
            "externalId": [
                {
                    "@type": "ExternalIdentifier",
                    "owner": "cpq-simulator",
                    "externalIdentifierType": "ProductOrder",
                    "id": "{{externalId}}",
                }
            ],
            "productOrderItem": [
                {
                    "id": "1",
                    "action": "modify",
                    "quantity": 1,
                    "product": _product("DIA upgrade", "ps-dia", 2000),
                    # Order intake refuses a modify item that names no
                    # installed-base entry.
                    "installedBaseReference": {
                        "id": DEMO_INSTALLED_BASE_ACTIVE_ENTRY_ID,
                        "inventoryType": "service",
                    },
                }
            ],
            "orderRelationship": [
                {"id": "{{relatedOrderId}}", "relationshipType": "supplements"}
            ],
            "place": [_place("Site A", "site-a")],
            "relatedParty": [
                {
                    "role": "customer",
                    "partyOrPartyRole": {
                        "@type": "PartyRef",
                        "id": "customer-a",
                        "name": "Acme Enterprises",
                    },
                }
            ],
            "billingAccount": {"@type": "BillingAccountRef", "id": "ba-acme"},
            "requestedStartDate": "2026-12-15T00:00:00Z",
            "requestedCompletionDate": "2027-01-15T00:00:00Z",
        },
    },
    # -- agreement-path templates (add-intake-routing-and-agreement, task 6.3) --
    # ``tpl-agreement-5site``: agreement-path, carries the agreement reference
    # for ``agr-1``, quantity within the contracted value (3 ≤ 5) and a
    # requested completion inside the agreement term → accepted.
    # ``tpl-misrouted-12site``: 12 sites, NO agreement reference → fires the
    # site-count routing rule (siteCount 12 > threshold 10) → rejected.
    # ``tpl-agreement-overqty``: agreement-path, quantity 8 > contracted 5 →
    # rejected by the contracted-value validation.
    "tpl-agreement-5site": {
        "id": "tpl-agreement-5site",
        "name": "Agreement-path bundle — five sites",
        "description": "Agreement-path order carrying the agreement reference for agr-1; quantity within the contracted value.",
        "productOrder": {
            "@type": "ProductOrder",
            "category": "enterprise",
            "externalId": [
                {
                    "@type": "ExternalIdentifier",
                    "owner": "cpq-simulator",
                    "externalIdentifierType": "ProductOrder",
                    "id": "{{externalId}}",
                }
            ],
            "agreementReference": _agreement_reference("agr-1"),
            "productOrderItem": [
                {
                    "id": "1",
                    "action": "add",
                    "quantity": 3,
                    "product": _product(
                        "OTT Security + DIA bundle",
                        AGREEMENT_DEMO_PRODUCT_SPEC_ID,
                        1000,
                    ),
                }
            ],
            "place": [
                _place(f"Site {chr(65 + i)}", f"site-{chr(97 + i)}") for i in range(5)
            ],
            "relatedParty": [
                {
                    "role": "customer",
                    "partyOrPartyRole": {
                        "@type": "PartyRef",
                        "id": AGREEMENT_DEMO_CUSTOMER_ID,
                        "name": "Acme Enterprises",
                    },
                }
            ],
            "billingAccount": {"@type": "BillingAccountRef", "id": "ba-acme"},
            "requestedStartDate": "2027-05-15T00:00:00Z",
            "requestedCompletionDate": "2027-06-15T00:00:00Z",
        },
    },
    "tpl-misrouted-12site": {
        "id": "tpl-misrouted-12site",
        "name": "Mis-routed bundle — twelve sites, no agreement reference",
        "description": "Twelve sites with no agreement reference; fires the site-count routing rule at the target (rejected, no retry).",
        "productOrder": {
            "@type": "ProductOrder",
            "category": "enterprise",
            "externalId": [
                {
                    "@type": "ExternalIdentifier",
                    "owner": "cpq-simulator",
                    "externalIdentifierType": "ProductOrder",
                    "id": "{{externalId}}",
                }
            ],
            "productOrderItem": [
                {
                    "id": "1",
                    "action": "add",
                    "quantity": 12,
                    "product": _product(
                        "OTT Security + DIA bundle",
                        AGREEMENT_DEMO_PRODUCT_SPEC_ID,
                        1000,
                    ),
                }
            ],
            "place": [_place(f"Site {i + 1}", f"site-{i + 1:02d}") for i in range(12)],
            "relatedParty": [
                {
                    "role": "customer",
                    "partyOrPartyRole": {
                        "@type": "PartyRef",
                        "id": AGREEMENT_DEMO_CUSTOMER_ID,
                        "name": "Acme Enterprises",
                    },
                }
            ],
            "billingAccount": {"@type": "BillingAccountRef", "id": "ba-acme"},
            "requestedStartDate": "2026-12-15T00:00:00Z",
            "requestedCompletionDate": "2027-01-15T00:00:00Z",
        },
    },
    "tpl-agreement-overqty": {
        "id": "tpl-agreement-overqty",
        "name": "Agreement-path bundle — over contracted quantity",
        "description": "Agreement-path order for agr-1 with quantity 8 > the contracted 5; rejected by the contracted-value validation.",
        "productOrder": {
            "@type": "ProductOrder",
            "category": "enterprise",
            "externalId": [
                {
                    "@type": "ExternalIdentifier",
                    "owner": "cpq-simulator",
                    "externalIdentifierType": "ProductOrder",
                    "id": "{{externalId}}",
                }
            ],
            "agreementReference": _agreement_reference("agr-1"),
            "productOrderItem": [
                {
                    "id": "1",
                    "action": "add",
                    "quantity": 8,
                    "product": _product(
                        "OTT Security + DIA bundle",
                        AGREEMENT_DEMO_PRODUCT_SPEC_ID,
                        1000,
                    ),
                }
            ],
            "place": [
                _place(f"Site {chr(65 + i)}", f"site-{chr(97 + i)}") for i in range(5)
            ],
            "relatedParty": [
                {
                    "role": "customer",
                    "partyOrPartyRole": {
                        "@type": "PartyRef",
                        "id": AGREEMENT_DEMO_CUSTOMER_ID,
                        "name": "Acme Enterprises",
                    },
                }
            ],
            "billingAccount": {"@type": "BillingAccountRef", "id": "ba-acme"},
            "requestedStartDate": "2027-05-15T00:00:00Z",
            "requestedCompletionDate": "2027-06-15T00:00:00Z",
        },
    },
    # -- lifecycle-demo templates (allow-retired-versions-for-lifecycle-orders,
    # LLD §6.2): five additive entries exercising the retired version's two
    # legs — accepted lifecycle orders (disconnect/change), the rejected
    # new-sales order, and the revision pair (modify accepted / add rejected)
    # against a lifecycle order created in the demo (``{{relatedOrderId}}``;
    # dedicated templates per the D5 choice — ``tpl-ott-dia-revision`` cites
    # ``ps-dia``, the wrong version state). The three modify/delete templates
    # carry the ``installedBaseReference`` on the seeded active entry
    # (``svc-seed-0001`` — the delivered lifecycle-accept target the
    # ``tpl-lifecycle-change-*`` templates cite; m-2077/m-2287: the
    # installed-base lifecycle validation requires a reference on every
    # ``modify``/``delete`` item). The add-action templates carry none —
    # ``add``/``noChange`` items skip the validation.
    "tpl-retired-disconnect": _lifecycle_order(
        "tpl-retired-disconnect",
        "Lifecycle demo — disconnect (delete) onto the retired version",
        "Disconnect order: action delete citing the retired lifecycle-demo version; accepted as a lifecycle order.",
        action="delete",
        entry_id=DEMO_INSTALLED_BASE_ACTIVE_ENTRY_ID,
    ),
    "tpl-retired-change": _lifecycle_order(
        "tpl-retired-change",
        "Lifecycle demo — change (modify) onto the retired version",
        "Change order: action modify citing the retired lifecycle-demo version; accepted as a lifecycle order.",
        action="modify",
        entry_id=DEMO_INSTALLED_BASE_ACTIVE_ENTRY_ID,
    ),
    "tpl-retired-new-sales": _lifecycle_order(
        "tpl-retired-new-sales",
        "Lifecycle demo — new sale (add) onto the retired version",
        "New-sales order: action add citing the retired lifecycle-demo version; rejected 400 naming item/version/state/reason (no retry).",
        action="add",
    ),
    "tpl-retired-revision-modify": _lifecycle_order(
        "tpl-retired-revision-modify",
        "Lifecycle demo — revision (modify) onto the retired version",
        "Revision amending the lifecycle order: action modify citing the retired version; accepted, the original unchanged apart from the revision relationship.",
        action="modify",
        revision=True,
        entry_id=DEMO_INSTALLED_BASE_ACTIVE_ENTRY_ID,
    ),
    "tpl-retired-revision-add": _lifecycle_order(
        "tpl-retired-revision-add",
        "Lifecycle demo — revision (add) onto the retired version",
        "Revision whose new item action add cites the retired version; rejected 400, the original order untouched.",
        action="add",
        revision=True,
    ),
    # -- installed-base lifecycle change-order demo templates
    # (add-installed-base-read-and-adopt, task 6.4) -------------------------
    "tpl-lifecycle-change-active": _installed_base_change_order(
        "tpl-lifecycle-change-active",
        "Lifecycle demo — change order referencing an active entry",
        "Change order (action modify) referencing the active seeded installed-base entry "
        f"'{DEMO_INSTALLED_BASE_ACTIVE_ENTRY_ID}'; accepted 201 with the validated reference recorded.",
        action="modify",
        entry_id=DEMO_INSTALLED_BASE_ACTIVE_ENTRY_ID,
    ),
    "tpl-lifecycle-change-unknown": _installed_base_change_order(
        "tpl-lifecycle-change-unknown",
        "Lifecycle demo — change order referencing an unknown entry",
        "Change order (action modify) referencing an installed-base entry the platform does not "
        "know; rejected 400 naming the item and the unknown entry, no order created.",
        action="modify",
        entry_id="ib-unknown-999",
    ),
    "tpl-lifecycle-change-terminated": _installed_base_change_order(
        "tpl-lifecycle-change-terminated",
        "Lifecycle demo — change order referencing a terminated entry",
        "Change order (action delete) referencing the terminated seeded installed-base entry "
        f"'{DEMO_INSTALLED_BASE_TERMINATED_ENTRY_ID}'; rejected 400 naming the item, the entry and its state.",
        action="delete",
        entry_id=DEMO_INSTALLED_BASE_TERMINATED_ENTRY_ID,
    ),
    # The 50-entry migration adoption payload for the demo story (design ›
    # Demo story): submitted as ONE adoptionBatch — no product order, service
    # order, orchestration plan or fulfillment instruction is created. The
    # record carries no ``productOrder`` (the CPQ submission surface is for
    # TMF622 orders); the demo reads this template and POSTs its
    # ``adoptionBatch`` to inventory-sync's ``/adoptionBatch``.
    "tpl-adoption-migration-50": {
        "id": "tpl-adoption-migration-50",
        "name": "Migration adoption — 50 existing service entries",
        "description": (
            "The 50-entry migration adoption payload for the demo story: existing service "
            "entries for the demo customers, submitted as one adoptionBatch (per-entry "
            "results, no fulfillment work)."
        ),
        "adoptionBatch": _migration_adoption_payload(50),
    },
    # -- project-hierarchy templates (add-project-hierarchy-model, task 5.1) --
    # ``tpl-umbrella-order``: agreement-path umbrella order — the TMF651
    # agreement reference only (no parent-order or project reference), three
    # sites, quantity within agr-1's contracted value; accepted as the project's
    # umbrella order (its sites register unreleased).
    # ``tpl-child-order``: child order naming the released site ``site-a`` with
    # the parent-order reference (the trigger's ``{{relatedOrderId}}``), the
    # parent's agreement ``agr-1`` and the project reference.
    HIERARCHY_UMBRELLA_TEMPLATE_ID: _hierarchy_order(
        HIERARCHY_UMBRELLA_TEMPLATE_ID,
        "Project hierarchy — umbrella order (agreement path, three sites)",
        "Agreement-path umbrella order for agr-1: TMF651 agreement reference only "
        "(no parent-order or project reference), three sites — accepted as the "
        "project's umbrella order; its sites register unreleased.",
        places=[
            _place("Site A", "site-a"),
            _place("Site B", "site-b"),
            _place("Site C", "site-c"),
        ],
        quantity=3,
    ),
    HIERARCHY_CHILD_TEMPLATE_ID: _hierarchy_order(
        HIERARCHY_CHILD_TEMPLATE_ID,
        "Project hierarchy — child order (parent, agreement and project references)",
        "Child order naming the released site site-a: carries the parent-order "
        "reference (the umbrella order supplied as relatedOrderId), the parent's "
        "agreement agr-1 and the project reference — validated against the parent, "
        "the project and the site's release state at intake.",
        places=[_place("Site A", HIERARCHY_DEMO_SITE_CODE)],
        quantity=1,
        parent_order_id="{{relatedOrderId}}",
        project_id=HIERARCHY_DEMO_PROJECT_ID,
    ),
}


#: The three demo agreements (design › Test design hooks; task 6.2):
#: ``agr-1`` active with a contracted quantity of 5 for the demo product spec
#: (``AGREEMENT_DEMO_PRODUCT_SPEC_ID``) and a period
#: ending 2027-06-30; ``agr-2`` suspended; ``agr-3`` naming ``cust-1``. The
#: agreement read surface serves them; the control surface can re-seed and
#: change state without redeployment.
SEED_AGREEMENTS: dict[str, dict[str, Any]] = {
    "agr-1": {
        "id": "agr-1",
        "@type": "Agreement",
        "name": "Acme enterprise agreement",
        "agreementType": "commercial",
        "status": "active",
        "agreementPeriod": _agreement_period(),
        "engagedParty": _engaged_party(),
        "agreementItem": [
            {
                "id": "ai-1",
                "name": "OTT Security + DIA",
                "productSpecification": {
                    "id": AGREEMENT_DEMO_PRODUCT_SPEC_ID,
                    "version": "1",
                    "@type": "ProductSpecificationRef",
                },
                "quantity": 5,
                "productCharacteristic": [
                    {"name": "bandwidthMbps", "valueType": "integer", "value": 1000}
                ],
                "price": {"amount": 1200.0, "currency": "USD"},
            }
        ],
    },
    "agr-2": {
        "id": "agr-2",
        "@type": "Agreement",
        "name": "Suspended agreement",
        "agreementType": "commercial",
        "status": "suspended",
        "agreementPeriod": _agreement_period(),
        "engagedParty": _engaged_party(),
        "agreementItem": [],
    },
    "agr-3": {
        "id": "agr-3",
        "@type": "Agreement",
        "name": "Agreement naming cust-1",
        "agreementType": "commercial",
        "status": "active",
        "agreementPeriod": _agreement_period(),
        "engagedParty": _engaged_party(),
        "agreementItem": [],
    },
}


@dataclass(frozen=True)
class SeedSummary:
    """What a seed run (re)created."""

    templates_seeded: int
    scenarios_seeded: int
    agreements_seeded: int
    config_created: bool


def _now_ms() -> int:
    return int(time.time() * 1000)


def seed_all(store: CpqSimulatorStore, *, restore_config: bool = False) -> SeedSummary:
    """Get-or-create the seeded state (design §4).

    ``restore_config=True`` (``POST /reset``) overwrites the config with the
    seeded defaults (counter back to 0); otherwise the config is created only
    when absent (``POST /seed`` and the deploy-time seed cannot wipe operator
    configuration).
    """
    templates_seeded = 0
    for template in SEED_TEMPLATES.values():
        item = {
            **CpqSimulatorStore.template_key(template["id"]),
            "id": template["id"],
            "name": template["name"],
            "description": template["description"],
            "productOrder": template.get("productOrder"),
            # The migration-adoption demo payload rides the template record
            # (no ``productOrder`` — the CPQ submission surface is for TMF622
            # orders; the demo POSTs this payload to inventory-sync).
            "adoptionBatch": template.get("adoptionBatch"),
            "createdAt": _now_iso(),
            "created_at": _now_ms(),
        }
        if store.put_template_if_absent(item):
            templates_seeded += 1

    scenarios_seeded = 0
    for script in SCENARIO_SCRIPTS.values():
        item = {
            **CpqSimulatorStore.scenario_key(script.name),
            **script.to_item(),
            "created_at": _now_ms(),
        }
        if store.put_scenario_if_absent(item):
            scenarios_seeded += 1

    agreements_seeded = 0
    for agreement in SEED_AGREEMENTS.values():
        item = {
            **CpqSimulatorStore.agreement_key(agreement["id"]),
            **agreement,
            "created_at": _now_ms(),
        }
        if store.put_agreement_if_absent(item):
            agreements_seeded += 1

    if restore_config:
        store.restore_config(DEFAULT_CONFIG)
        config_created = True
    else:
        config_created = store.put_config_if_absent(DEFAULT_CONFIG)

    return SeedSummary(
        templates_seeded=templates_seeded,
        scenarios_seeded=scenarios_seeded,
        agreements_seeded=agreements_seeded,
        config_created=config_created,
    )


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """CloudFormation Provider ``onEvent`` handler for the seed resource.

    Create/Update run the idempotent :func:`seed_all` (get-or-create; an
    existing item — including the operator's config — is never overwritten);
    Delete is a no-op (the seeded items go with the state table on teardown).
    Returns ``{PhysicalResourceId, Data}``; failures are logged in full and
    re-raised generically so no internal detail reaches the CloudFormation
    ``Reason``. The handler touches no secret.
    """
    physical_id = event.get("PhysicalResourceId") or SEED_PHYSICAL_RESOURCE_ID
    if event.get("RequestType") == "Delete":
        return {"PhysicalResourceId": physical_id}
    try:
        store = CpqSimulatorStore(os.environ["CPQ_STATE_TABLE_NAME"])
        summary = seed_all(store, restore_config=False)
    except Exception:
        logger.exception("cpq-simulator seed failed")
        raise RuntimeError("CPQ simulator seed failed (see CloudWatch Logs)") from None
    logger.info(
        "cpq-simulator seed completed",
        extra={
            "templatesSeeded": summary.templates_seeded,
            "scenariosSeeded": summary.scenarios_seeded,
            "agreementsSeeded": summary.agreements_seeded,
            "configCreated": summary.config_created,
        },
    )
    return {
        "PhysicalResourceId": physical_id,
        "Data": {
            "templatesSeeded": summary.templates_seeded,
            "scenariosSeeded": summary.scenarios_seeded,
            "agreementsSeeded": summary.agreements_seeded,
            "configCreated": summary.config_created,
        },
    }
