"""Shared test helpers for the order-intake stub suite (not a conftest).

Lives in a uniquely-named module so this suite and the CPQ simulator suite can
be collected in one pytest run without their ``conftest`` modules colliding on
``sys.path``.

Following the delivered service-catalog precedent, the authorized tests stage a
verified caller by monkeypatching ``galaxy_common.handler.authenticate`` (the
``api`` fixture does this); the unauthenticated test exercises the real auth
path (no token → ``MissingToken`` → 401) without any monkeypatch. So this suite
needs no JWKS/audience environment and is independent of the CPQ suite's.
"""

from __future__ import annotations

import json
from typing import Any

from galaxy_common.testing import make_api_event

from stub_order_intake import router

BASE = "/tmf-api/productOrderingManagement/v5"
STUB_TABLE = "stub-orders-test"


def valid_product_order(**overrides: Any) -> dict[str, Any]:
    """A valid three-site ProductOrder body (the happy template's shape)."""
    order: dict[str, Any] = {
        "@type": "ProductOrder",
        "externalId": [
            {"@type": "ExternalIdentifier", "owner": "cpq-simulator", "id": "ext-1"}
        ],
        "productOrderItem": [
            {
                "id": "1",
                "action": "add",
                "product": {
                    "@type": "Product",
                    "productSpecification": {
                        "id": "ps-ott-security-dia",
                        "version": "1",
                    },
                },
            }
        ],
        "place": [
            {"@type": "GeographicSite", "name": "Site A", "code": "site-a"},
            {"@type": "GeographicSite", "name": "Site B", "code": "site-b"},
            {"@type": "GeographicSite", "name": "Site C", "code": "site-c"},
        ],
        "relatedParty": [
            {
                "role": "customer",
                "partyOrPartyRole": {"@type": "PartyRef", "id": "party-acme"},
            }
        ],
        "billingAccount": {"@type": "BillingAccountRef", "id": "ba-acme"},
    }
    order.update(overrides)
    return order


class Api:
    """Drives the stub router like API Gateway would and decodes the response.

    The ``api`` fixture monkeypatches ``galaxy_common.handler.authenticate`` to
    stage the simulator's verified caller, so no real token is needed here.
    """

    def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any, dict[str, str]]:
        event = make_api_event(
            method=method,
            path=path if path.startswith(BASE) else f"{BASE}{path}",
            headers=dict(headers or {}),
            body=body,
        )
        result = router.handler(event, None)
        payload = json.loads(result["body"]) if result.get("body") else None
        return result["statusCode"], payload, result["headers"]
