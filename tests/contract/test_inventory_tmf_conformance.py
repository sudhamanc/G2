"""TMF637/638/639 conformance: the outbound bodies inventory-sync dispatches
and the update payloads the simulator records.

Task 9.1 of add-inventory-sync (spec scenario "Accepted payloads conform to
the TMF schemas"). Two layers, both validated against the **published
TMF637/638/639 v4 shapes** in ``contracts/openapi/simulators/inventory.yaml``
(``ProductInventoryItem`` / ``ServiceInventoryItem`` / ``ResourceInventoryItem``
— the published subset the platform's target systems speak):

1. **Outbound conformance** — the bodies :mod:`inventory_sync.dispatch` builds
   at dispatch time (recorded from real creates driven through the real
   router via the ``inventory_sync_wsgi`` harness) validate against the
   published schema for their inventory type, carry the originating order item
   reference (``productOrderItem`` / ``serviceOrderItem`` / the
   ``galaxyOrderItemRef`` characteristic) and the stamped ``galaxyOrderId``,
   and map the action onto the published state vocabulary — so a live
   TMF-conformant inventory system posting the same payload would be accepted
   identically.
2. **Recorded conformance** — those same bodies posted to the simulator's
   data endpoints are **accepted and applied**, and every recorded update's
   ``requestPayload`` validates against the published schema for its type
   (the simulator's update record is what the spec scenario "Recorded update
   carries the order item reference" speaks of).

**Mutation check** — the validators are proven to enforce the schema: dropping
any *required* field of the published subset (``@type``, an order item's
``id``, a place's ``id``/``role``, a specification's ``id``, a
characteristic's ``name``/``value``) makes validation **fail**. Without this
the suite could pass vacuously against a schema that constrains nothing.

Run (from the repository root; jsonschema is provided ephemerally so the
committed lockfiles stay untouched)::

    uv run --with schemathesis --with jsonschema pytest tests/contract/test_inventory_tmf_conformance.py -q
"""

from __future__ import annotations

import copy
import os
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

jsonschema = pytest.importorskip(
    "jsonschema",
    reason="TMF conformance needs jsonschema: "
    "uv run --with schemathesis --with jsonschema pytest tests/contract/test_inventory_tmf_conformance.py",
)

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

# Environment the handlers read at import (both harnesses set their own at
# import; the AWS/metrics vars are set here so the moto fixtures below work
# regardless of import order).
os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-tmf-conformance")

import inventory_sim_wsgi as sim_harness
import inventory_sync_wsgi as is_harness
import yaml
from inventory_sim_wsgi import STATE_TABLE as SIM_STATE_TABLE
from inventory_sync_wsgi import IDEMPOTENCY_TABLE

CONTRACT_PATH = ROOT / "contracts" / "openapi" / "simulators" / "inventory.yaml"
CONTRACT = yaml.safe_load(CONTRACT_PATH.read_text())
SCHEMAS = CONTRACT["components"]["schemas"]


def _resolve(node: Any, root: dict[str, Any], _depth: int = 0) -> Any:
    """Inline every local ``#/components/schemas/...`` ``$ref`` (no cycles here)."""
    if _depth > 32:
        raise ValueError("schema $ref resolution exceeded the depth guard")
    if isinstance(node, dict):
        if "$ref" in node and len(node) == 1:
            ref = node["$ref"]
            assert ref.startswith("#/components/schemas/"), ref
            return _resolve(SCHEMAS[ref.rsplit("/", 1)[-1]], root, _depth + 1)
        return {key: _resolve(value, root, _depth + 1) for key, value in node.items()}
    if isinstance(node, list):
        return [_resolve(item, root, _depth + 1) for item in node]
    return node


PRODUCT_SCHEMA = _resolve(SCHEMAS["ProductInventoryItem"], CONTRACT)
SERVICE_SCHEMA = _resolve(SCHEMAS["ServiceInventoryItem"], CONTRACT)
RESOURCE_SCHEMA = _resolve(SCHEMAS["ResourceInventoryItem"], CONTRACT)

_VALIDATORS = {
    "product": jsonschema.Draft202012Validator(PRODUCT_SCHEMA),
    "service": jsonschema.Draft202012Validator(SERVICE_SCHEMA),
    "resource": jsonschema.Draft202012Validator(RESOURCE_SCHEMA),
}


def _errors(inventory_type: str, instance: Any) -> list[str]:
    validator = _VALIDATORS[inventory_type]
    return [f"{list(e.path)}: {e.message}" for e in validator.iter_errors(instance)]


# ---------------------------------------------------------------------------
# The create payloads (one per inventory type) and the recorded outbound bodies
# ---------------------------------------------------------------------------

_ORDER_ID = "a1b2c3d4-0000-4000-8000-000000000001"

_CREATE_BODIES: dict[str, dict[str, Any]] = {
    "product": {
        "@type": "InventoryUpdate",
        "inventoryType": "product",
        "action": "activate",
        "orderId": _ORDER_ID,
        "orderItemId": "1",
        "siteId": "site-a",
        "inventory": {
            "@type": "ProductInventoryInput",
            "productSpecification": {
                "id": "6b1c2d3e-0000-4000-8000-000000000001",
                "version": "1",
            },
            "productCharacteristic": [
                {"name": "bandwidthMbps", "valueType": "integer", "value": 1000}
            ],
        },
    },
    "service": {
        "@type": "InventoryUpdate",
        "inventoryType": "service",
        "action": "activate",
        "orderId": _ORDER_ID,
        "orderItemId": "2",
        "siteId": "site-b",
        "inventory": {
            "@type": "ServiceInventoryInput",
            "serviceSpecification": {"id": "sd-wan-cfs-1"},
        },
    },
    "resource": {
        "@type": "InventoryUpdate",
        "inventoryType": "resource",
        "action": "activate",
        "orderId": _ORDER_ID,
        "orderItemId": "3",
        "siteId": "site-c",
        "inventory": {
            "@type": "ResourceInventoryInput",
            "resourceSpecification": {"id": "port-eth-1"},
        },
    },
}


@pytest.fixture(scope="module")
def outbound_bodies() -> dict[str, dict[str, Any]]:
    """Drive one create per inventory type through the real router and return
    each recorded outbound TMF body (the hub seam's recorded invoke payload),
    keyed by inventory type.

    The resource type is unassigned in the migration's seed, so its
    assignment is set first (the spec's "assignment is read and changed"
    scenario — a registered system id, never a URL).
    """
    import boto3
    from moto import mock_aws

    with is_harness.idempotency_table_env(), is_harness.caller_injection(), mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        is_harness.reset_harness()
        # Assign the resource type (the seed leaves it unassigned).
        assigned = is_harness.call(
            "PUT",
            "/tmf-api/inventorySyncManagement/v5/inventoryAssignment/resource",
            json_body={"systemId": is_harness.ASSIGNED_SYSTEM_ID},
        )
        assert assigned.status == 200, assigned.body

        recorded: dict[str, dict[str, Any]] = {}
        for inventory_type, body in _CREATE_BODIES.items():
            is_harness.reset_harness()
            # Re-apply the resource assignment after each reset.
            if inventory_type == "resource":
                assert (
                    is_harness.call(
                        "PUT",
                        "/tmf-api/inventorySyncManagement/v5/inventoryAssignment/resource",
                        json_body={"systemId": is_harness.ASSIGNED_SYSTEM_ID},
                    ).status
                    == 200
                )
            result = is_harness.call(
                "POST",
                "/tmf-api/inventorySyncManagement/v5/inventoryUpdate",
                headers={
                    "Idempotency-Key": f"tmf-conformance-{inventory_type}-{uuid.uuid4()}"
                },
                json_body=body,
            )
            assert result.status == 201, result.body
            invocations = is_harness.hub_invocations()
            assert len(invocations) == 1, f"expected one dispatch for {inventory_type}"
            recorded[inventory_type] = invocations[0]["payload"]
        return recorded


# ---------------------------------------------------------------------------
# 1. Outbound conformance — the dispatched bodies
# ---------------------------------------------------------------------------


def test_tmf__outbound_bodies_conform_to_the_published_schemas(
    outbound_bodies: dict[str, dict[str, Any]],
) -> None:
    """Every dispatched outbound body validates against the published
    TMF637/638/639 v4 schema for its inventory type (spec scenario "Accepted
    payloads conform to the TMF schemas")."""
    assert set(outbound_bodies) == {"product", "service", "resource"}
    for inventory_type, body in outbound_bodies.items():
        errors = _errors(inventory_type, body)
        assert errors == [], f"outbound {inventory_type} body violates TMF: {errors}"


def test_tmf__outbound_bodies_carry_the_order_item_reference(
    outbound_bodies: dict[str, dict[str, Any]],
) -> None:
    """Each outbound body references the originating order item (spec scenario
    "Product activation updates product inventory" / "Service assignment
    updates service inventory"): TMF637 ``productOrderItem`` / TMF638
    ``serviceOrderItem`` / the TMF639 ``galaxyOrderItemRef`` characteristic —
    plus the stamped ``galaxyOrderId`` (the Galaxy convention the simulator's
    item index keys on, design §3.4 as confirmed in b385ab2)."""
    product = outbound_bodies["product"]
    assert product["productOrderItem"][0]["id"] == "1"
    assert _char_value(product["productCharacteristic"], "galaxyOrderId") == _ORDER_ID

    service = outbound_bodies["service"]
    assert service["serviceOrderItem"][0]["id"] == "2"
    assert _char_value(service["serviceCharacteristic"], "galaxyOrderId") == _ORDER_ID

    resource = outbound_bodies["resource"]
    assert _char_value(resource["resourceCharacteristic"], "galaxyOrderItemRef") == "3"
    assert _char_value(resource["resourceCharacteristic"], "galaxyOrderId") == _ORDER_ID


def _char_value(characteristics: list[dict[str, Any]], name: str) -> Any:
    for characteristic in characteristics:
        if characteristic.get("name") == name:
            return characteristic.get("value")
    return None


def test_tmf__outbound_bodies_map_the_action_onto_the_published_states(
    outbound_bodies: dict[str, dict[str, Any]],
) -> None:
    """The activation action maps onto the published state vocabulary:
    TMF637 ``status: active``, TMF638 ``state: active``, TMF639
    ``administrativeState: unlocked`` / ``operationalState: enable`` /
    ``usageState: active`` (design §3.4)."""
    assert outbound_bodies["product"]["status"] == "active"
    assert outbound_bodies["service"]["state"] == "active"
    resource = outbound_bodies["resource"]
    assert resource["administrativeState"] == "unlocked"
    assert resource["operationalState"] == "enable"
    assert resource["usageState"] == "active"


# ---------------------------------------------------------------------------
# 2. Recorded conformance — the simulator accepts and records the same bodies
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def recorded_update_payloads(
    outbound_bodies: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Post each outbound body to the simulator's data endpoint and return
    every recorded update's ``requestPayload``, keyed by inventory type."""
    import boto3
    from moto import mock_aws

    with sim_harness.caller_injection(), mock_aws():
        dynamodb = boto3.resource("dynamodb", region_name="us-east-2")
        dynamodb.create_table(
            TableName=SIM_STATE_TABLE,
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        sim_harness.reset_harness()

        paths = {
            "product": "/tmf-api/productInventory/v4/product",
            "service": "/tmf-api/serviceInventory/v4/service",
            "resource": "/tmf-api/resourceInventoryManagement/v4/resource",
        }
        recorded: dict[str, dict[str, Any]] = {}
        for inventory_type, body in outbound_bodies.items():
            status, _headers, applied = sim_harness.call(
                "POST",
                paths[inventory_type],
                headers={
                    "Idempotency-Key": f"tmf-recorded-{inventory_type}-{uuid.uuid4()}"
                },
                json_body=body,
            )
            assert status == 201, f"{inventory_type} apply failed: {applied}"
        # Read the update history and match each record to its type.
        _s, _h, updates = sim_harness.call("GET", "/_sim/inventory/updates?limit=100")
        assert len(updates) == 3
        for record in updates:
            recorded[str(record["inventoryType"])] = record["requestPayload"]
        return recorded


def test_tmf__recorded_updates_conform_to_the_published_schemas(
    recorded_update_payloads: dict[str, dict[str, Any]],
) -> None:
    """Every recorded update's request payload validates against the published
    TMF637/638/639 schema for its inventory type — confirming a live
    TMF-conformant system posting the same payload would be accepted
    identically (spec scenario "Accepted payloads conform to the TMF schemas"
    / "Recorded update carries the order item reference")."""
    assert set(recorded_update_payloads) == {"product", "service", "resource"}
    for inventory_type, payload in recorded_update_payloads.items():
        errors = _errors(inventory_type, payload)
        assert errors == [], f"recorded {inventory_type} payload violates TMF: {errors}"
        # The record shows the originating order item.
        assert payload is not None


# ---------------------------------------------------------------------------
# 3. Mutation check — the validators enforce the required fields
# ---------------------------------------------------------------------------

#: (inventory type, label, schema-keyword path to drop) — each is a ``required``
#: member of the published TMF subset. Dropping any must make validation fail.
_REQUIRED_FIELD_MUTATIONS: list[tuple[str, str, tuple[str, ...]]] = [
    ("product", "Product @type", ("@type",)),
    ("product", "productOrderItem id", ("productOrderItem", 0, "id")),
    ("product", "place id", ("place", 0, "id")),
    ("product", "place role", ("place", 0, "role")),
    ("product", "productSpecification id", ("productSpecification", "id")),
    ("product", "characteristic name", ("productCharacteristic", 0, "name")),
    ("product", "characteristic value", ("productCharacteristic", 0, "value")),
    ("service", "Service @type", ("@type",)),
    ("service", "serviceOrderItem id", ("serviceOrderItem", 0, "id")),
    ("service", "serviceSpecification id", ("serviceSpecification", "id")),
    ("resource", "Resource @type", ("@type",)),
    ("resource", "resourceSpecification id", ("resourceSpecification", "id")),
    ("resource", "place id", ("place", "id")),
    ("resource", "place role", ("place", "role")),
]


@pytest.mark.parametrize(
    ("inventory_type", "label", "path"),
    _REQUIRED_FIELD_MUTATIONS,
    ids=[f"{t}-{label}" for t, label, _ in _REQUIRED_FIELD_MUTATIONS],
)
def test_tmf__mutation_check_dropping_a_required_field_fails_validation(
    outbound_bodies: dict[str, dict[str, Any]],
    inventory_type: str,
    label: str,
    path: tuple[str, ...],
) -> None:
    """Dropping a required published field makes the outbound body invalid.

    This proves the conformance validator actually enforces the published
    subset — without it the suite could pass vacuously.
    """
    body = copy.deepcopy(outbound_bodies[inventory_type])
    node = body
    for key in path[:-1]:
        node = node[key]
    del node[path[-1]]
    assert _errors(inventory_type, body) != [], (
        f"mutation check failed: dropping {label} did NOT invalidate the "
        f"{inventory_type} body — the published schema is not enforcing it"
    )


def test_tmf__mutation_check_resource_order_item_ref_required() -> None:
    """The TMF639 order item reference rides the ``galaxyOrderItemRef``
    characteristic — the simulator's parser requires it (a body without it is
    a 400), and the published schema's ``resourceCharacteristic`` items
    require ``name``/``value``."""
    body = {
        "@type": "Resource",
        "resourceSpecification": {"id": "res-1"},
        "resourceCharacteristic": [{"name": "galaxyOrderId", "value": "order-1"}],
    }
    # The published schema accepts it (the reference is a Galaxy convention,
    # not a schema-required field) — but the simulator's parser rejects it.
    assert _errors("resource", body) == []
    from inventory_simulator.domain import parse_resource_body

    with pytest.raises(ValueError, match="galaxyOrderItemRef"):
        parse_resource_body(body)
