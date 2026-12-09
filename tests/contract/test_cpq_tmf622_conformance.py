"""TMF622 conformance: the order payloads the simulator builds and records.

Task 7.2 of add-cpq-simulator (spec scenario "Order payloads conform to the
TMF622 schema"). Every order the simulator submits — built from a seeded
template by :func:`cpq_simulator.domain.build_product_order` /
:func:`build_cancel_product_order`, and every request body actually recorded
by a submission — MUST be a valid instance of the **published TMF622 v5-shaped
subset** in ``contracts/openapi/simulators/cpq.yaml`` (``ProductOrder`` /
``CancelProductOrder`` and their sub-schemas), so a live CPQ posting the same
payload would be accepted identically.

Two layers:

1. **Builder conformance** — the orders built from the three seeded templates
   (three-site happy, invalid variant, revision) and the cancellation builder
   validate against the published schemas.
2. **Recorded conformance** — submissions driven through the real router
   (happy, revision, cancellation) record their request payload; every
   recorded ``request`` validates against the published ``Submission.request``
   anyOf (``ProductOrder`` | ``CancelProductOrder``).

**Mutation check** — the validator is proven to enforce the schema: dropping
any *required* field of the subset (``@type``, an item's ``action``/``id``, a
product's ``productSpecification``, a place's ``name``, …) makes validation
**fail**. Without this the suite could pass vacuously against a schema that
constrains nothing.

Run (from the repository root; jsonschema is provided ephemerally so the
committed lockfiles stay untouched)::

    uv run --with jsonschema pytest tests/contract/test_cpq_tmf622_conformance.py -q
"""

from __future__ import annotations

import copy
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

jsonschema = pytest.importorskip(
    "jsonschema",
    reason="TMF622 conformance needs jsonschema: "
    "uv run --with jsonschema pytest tests/contract/test_cpq_tmf622_conformance.py",
)

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "simulators" / "cpq" / "src"))

# Environment the handlers read at import (the recorded-submission layer drives
# the real router). Set BEFORE importing cpq_simulator.
os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-tmf622"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-tmf622-conformance")
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-tmf622-conformance")

import yaml  # noqa: E402

from cpq_simulator.domain import (  # noqa: E402
    build_cancel_product_order,
    build_product_order,
)
from cpq_simulator.seed import SEED_TEMPLATES  # noqa: E402

CONTRACT_PATH = ROOT / "contracts" / "openapi" / "simulators" / "cpq.yaml"
CONTRACT = yaml.safe_load(CONTRACT_PATH.read_text())
SCHEMAS = CONTRACT["components"]["schemas"]

CREATION_DATE = "2026-12-06T00:00:00Z"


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


PRODUCT_ORDER_SCHEMA = _resolve(SCHEMAS["ProductOrder"], CONTRACT)
CANCEL_PRODUCT_ORDER_SCHEMA = _resolve(SCHEMAS["CancelProductOrder"], CONTRACT)
#: The contract's ``Submission.request`` anyOf — what a recorded request must match.
SUBMISSION_REQUEST_SCHEMA = _resolve(SCHEMAS["Submission"]["properties"]["request"], CONTRACT)

_ORDER_VALIDATOR = jsonschema.Draft202012Validator(PRODUCT_ORDER_SCHEMA)
_CANCEL_VALIDATOR = jsonschema.Draft202012Validator(CANCEL_PRODUCT_ORDER_SCHEMA)
_REQUEST_VALIDATOR = jsonschema.Draft202012Validator(SUBMISSION_REQUEST_SCHEMA)


def _errors(validator: jsonschema.Draft202012Validator, instance: Any) -> list[str]:
    return [f"{list(e.path)}: {e.message}" for e in validator.iter_errors(instance)]


def _build(template_id: str, *, related_order_id: str | None = None) -> dict[str, Any]:
    """Build the order the simulator submits for a seeded template."""
    template = SEED_TEMPLATES[template_id]
    return build_product_order(
        template["productOrder"],
        external_id="cpq-conformance-1",
        related_order_id=related_order_id,
        creation_date=CREATION_DATE,
    )


# ---------------------------------------------------------------------------
# 1. Builder conformance — the seeded templates' built orders
# ---------------------------------------------------------------------------


def test_tmf622__happy_template_builds_a_valid_product_order() -> None:
    """The three-site happy template builds a valid TMF622 ``ProductOrder``."""
    order = _build("tpl-ott-dia-3site")
    assert _errors(_ORDER_VALIDATOR, order) == []
    # The specs require the builder to populate these (runtime obligation).
    assert order["@type"] == "ProductOrder"
    assert len(order["place"]) == 3
    assert order["externalId"] and order["externalId"][0]["id"] == "cpq-conformance-1"
    assert all(item["action"] in {"add", "modify", "delete", "noChange"} for item in order["productOrderItem"])
    assert order["relatedParty"] and order["billingAccount"]


def test_tmf622__revision_template_builds_a_valid_product_order() -> None:
    """The revision template builds a valid ``ProductOrder`` referencing the related order."""
    order = _build("tpl-ott-dia-revision", related_order_id="po-1")
    assert _errors(_ORDER_VALIDATOR, order) == []
    assert order["productOrderItem"][0]["action"] == "modify"
    assert order["orderRelationship"][0]["id"] == "po-1"


def test_tmf622__cancellation_builder_shape_is_valid() -> None:
    """The cancellation builder produces a valid TMF622 ``CancelProductOrder``."""
    cancel = build_cancel_product_order("po-1", creation_date=CREATION_DATE)
    assert _errors(_CANCEL_VALIDATOR, cancel) == []
    assert cancel["@type"] == "CancelProductOrder"
    assert cancel["productOrder"]["id"] == "po-1"


# ---------------------------------------------------------------------------
# 2. Recorded conformance — submissions driven through the real router
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def recorded_requests() -> dict[str, dict[str, Any]]:
    """Drive happy / revision / cancellation through the real router and
    return each recorded submission's ``request`` payload, keyed by scenario.

    Uses the shared contract harness (``cpq_simulator_wsgi``): its admin-caller
    injection, fake target client / channels / sleep and DNS fake, and its
    **default table names**. The idempotency table name must match the contract
    and security modules — the ``IdempotencyGateway`` caches its persistence
    layer (and the table name) on first use, so a divergent name here would
    make the cached layer look for a table absent from this module's moto
    context.
    """
    import boto3
    from moto import mock_aws

    sys.path.insert(0, str(ROOT / "tests" / "contract"))
    import cpq_simulator_wsgi as harness
    from galaxy_common.testing import make_api_event

    from cpq_simulator.router import handler

    with harness.idempotency_table_env(), harness.admin_caller(), mock_aws():
        dynamodb = boto3.resource("dynamodb", region_name="us-east-2")
        dynamodb.create_table(
            TableName=harness.STATE_TABLE,
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
                {"AttributeName": "entity", "AttributeType": "S"},
                {"AttributeName": "created_at", "AttributeType": "N"},
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "gsi1",
                    "KeySchema": [
                        {"AttributeName": "entity", "KeyType": "HASH"},
                        {"AttributeName": "created_at", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        dynamodb.create_table(
            TableName=harness.IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        # The harness installs the fakes (admin caller, fake target/channels,
        # DNS) and seeds the run state pointing at the configured target.
        harness.reset_harness()

        def call(method: str, path: str, body: Any = None) -> tuple[int, dict[str, Any]]:
            event = make_api_event(
                method=method,
                path=path,
                headers={
                    "Authorization": "Bearer tmf622-token",
                    "Content-Type": "application/json",
                    "Idempotency-Key": f"tmf622-{method}-{path}-{uuid.uuid4()}",
                },
                body=body,
            )
            result = handler(event, None)
            return int(result["statusCode"]), json.loads(result["body"]) if result.get("body") else {}

        recorded: dict[str, dict[str, Any]] = {}
        # happy
        status, record = call("POST", "/_sim/cpq/submissions", body={})
        assert status == 201, record
        recorded["happy"] = record["request"]
        # revision
        call("PUT", "/_sim/cpq/scenario", body={"scenario": "revision"})
        status, record = call(
            "POST", "/_sim/cpq/submissions", body={"relatedOrderId": "po-1"}
        )
        assert status == 201, record
        recorded["revision"] = record["request"]
        # cancellation
        call("PUT", "/_sim/cpq/scenario", body={"scenario": "cancellation"})
        status, record = call(
            "POST", "/_sim/cpq/submissions", body={"relatedOrderId": "po-1"}
        )
        assert status == 201, record
        recorded["cancellation"] = record["request"]
        return recorded


def test_tmf622__recorded_submissions_conform_to_the_published_schema(
    recorded_requests: dict[str, dict[str, Any]],
) -> None:
    """Every recorded submission's request body validates against the
    published ``Submission.request`` anyOf (ProductOrder | CancelProductOrder).
    """
    recorded = recorded_requests
    assert set(recorded) == {"happy", "revision", "cancellation"}
    for scenario, request in recorded.items():
        errors = _errors(_REQUEST_VALIDATOR, request)
        assert errors == [], f"recorded {scenario} request violates TMF622: {errors}"


# ---------------------------------------------------------------------------
# 3. Mutation check — the validator enforces the required fields
# ---------------------------------------------------------------------------

#: (label, schema-keyword path to drop) — each is a ``required`` member of the
#: TMF622 subset. Dropping any must make validation fail.
_REQUIRED_FIELD_MUTATIONS: list[tuple[str, tuple[str, ...]]] = [
    ("ProductOrder @type", ("@type",)),
    ("externalId entry @type", ("externalId", 0, "@type")),
    ("externalId entry id", ("externalId", 0, "id")),
    ("productOrderItem id", ("productOrderItem", 0, "id")),
    ("productOrderItem action", ("productOrderItem", 0, "action")),
    ("product @type", ("productOrderItem", 0, "product", "@type")),
    ("product productSpecification", ("productOrderItem", 0, "product", "productSpecification")),
    ("productSpecification id", ("productOrderItem", 0, "product", "productSpecification", "id")),
    ("characteristic name", ("productOrderItem", 0, "product", "productCharacteristic", 0, "name")),
    ("place @type", ("place", 0, "@type")),
    ("place name", ("place", 0, "name")),
    ("relatedParty role", ("relatedParty", 0, "role")),
    ("relatedParty partyOrPartyRole", ("relatedParty", 0, "partyOrPartyRole")),
    ("partyRef id", ("relatedParty", 0, "partyOrPartyRole", "id")),
    ("billingAccount id", ("billingAccount", "id")),
]


@pytest.mark.parametrize("label,path", _REQUIRED_FIELD_MUTATIONS, ids=[m[0] for m in _REQUIRED_FIELD_MUTATIONS])
def test_tmf622__mutation_check_dropping_a_required_field_fails_validation(
    label: str, path: tuple[str, ...]
) -> None:
    """Dropping a required TMF622 field makes the built order invalid.

    This proves the conformance validator actually enforces the published
    subset — without it the suite could pass vacuously.
    """
    order = _build("tpl-ott-dia-3site")
    mutated = copy.deepcopy(order)
    node = mutated
    for key in path[:-1]:
        node = node[key]
    del node[path[-1]]
    assert _errors(_ORDER_VALIDATOR, mutated) != [], (
        f"mutation check failed: dropping {label} did NOT invalidate the order — "
        "the published schema is not enforcing it"
    )


def test_tmf622__mutation_check_order_relationship_required_fields() -> None:
    """The revision shape's ``orderRelationship`` required fields are enforced."""
    order = _build("tpl-ott-dia-revision", related_order_id="po-1")
    assert _errors(_ORDER_VALIDATOR, order) == []
    mutated = copy.deepcopy(order)
    del mutated["orderRelationship"][0]["relationshipType"]
    assert _errors(_ORDER_VALIDATOR, mutated) != []