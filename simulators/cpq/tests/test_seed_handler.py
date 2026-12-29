"""Unit tests for the CFN Provider seed handler (board m-0192, design §4/§6b).

``cpq_simulator.seed.lambda_handler`` is the ``onEvent`` handler wired to
``Custom::GalaxyCpqSimulatorSeed`` (infra/lib/cpq-simulator-stack.ts). These
tests drive it against a moto-backed state table: Create/Update run the
idempotent get-or-create seed (never overwriting operator config), Delete is a
no-op, and failures re-raise with a generic message (no internal detail in the
CloudFormation ``Reason``).
"""

from __future__ import annotations

from typing import Any

import boto3
import pytest

from cpq_simulator.domain import (
    SCENARIO_NAMES,
    SCENARIO_SCRIPTS,
    validate_scenario_name,
)
from cpq_simulator.seed import (
    DEMO_INSTALLED_BASE_ACTIVE_ENTRY_ID,
    LIFECYCLE_DEMO_PRODUCT_SPEC_ID,
    SEED_AGREEMENTS,
    SEED_PHYSICAL_RESOURCE_ID,
    SEED_TEMPLATES,
    lambda_handler,
)
from cpq_simulator.store import CpqSimulatorStore

TABLE = "cpq-simulator-state-test"


@pytest.fixture
def seeded_env(_moto_aws: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A moto state table + the ``CPQ_STATE_TABLE_NAME`` the handler reads."""
    dynamodb = boto3.resource("dynamodb", region_name="us-east-2")
    client = dynamodb.meta.client
    try:
        client.delete_table(TableName=TABLE)
    except client.exceptions.ResourceNotFoundException:
        pass
    dynamodb.create_table(
        TableName=TABLE,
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
    monkeypatch.setenv("CPQ_STATE_TABLE_NAME", TABLE)
    yield CpqSimulatorStore(TABLE)


def test_create_seeds_everything_and_returns_data(seeded_env: Any) -> None:
    out = lambda_handler({"RequestType": "Create"}, None)

    assert out["PhysicalResourceId"] == SEED_PHYSICAL_RESOURCE_ID
    assert out["Data"] == {
        "templatesSeeded": len(SEED_TEMPLATES),
        "scenariosSeeded": len(SCENARIO_SCRIPTS),
        "agreementsSeeded": len(SEED_AGREEMENTS),
        "configCreated": True,
    }
    # The seeded state is actually in the table.
    assert seeded_env.get_config() is not None
    assert len(seeded_env.list_templates()) == len(SEED_TEMPLATES)
    assert len(seeded_env.list_scenarios()) == len(SCENARIO_SCRIPTS)
    assert len(seeded_env.list_agreements()) == len(SEED_AGREEMENTS)


def test_lifecycle_templates_and_scenarios_are_seeded(seeded_env: Any) -> None:
    """The five lifecycle-demo templates + scenarios (allow-retired-versions-
    for-lifecycle-orders §6.2–§6.3) are get-or-create seeded: the templates
    cite the lifecycle-demo spec id under the design's actions, the revision
    pair carries the ``{{relatedOrderId}}`` supplements relationship, and the
    scenario set grows to twelve. The three modify/delete templates carry the
    ``installedBaseReference`` on the seeded active entry (m-2077/m-2287 —
    the installed-base lifecycle validation); the add-action templates carry
    none (``add``/``noChange`` skip the validation)."""
    lambda_handler({"RequestType": "Create"}, None)
    templates = {t["id"]: t for t in seeded_env.list_templates()}
    expected = {
        "tpl-retired-disconnect": "delete",
        "tpl-retired-change": "modify",
        "tpl-retired-new-sales": "add",
        "tpl-retired-revision-modify": "modify",
        "tpl-retired-revision-add": "add",
    }
    for template_id, action in expected.items():
        template = templates[template_id]
        order = template["productOrder"]
        item = order["productOrderItem"][0]
        assert item["action"] == action
        assert (
            item["product"]["productSpecification"]["id"]
            == LIFECYCLE_DEMO_PRODUCT_SPEC_ID
        )
        assert LIFECYCLE_DEMO_PRODUCT_SPEC_ID == (
            "ee2ff0aa-fe4d-5c52-a316-25bac14436df"
        )
        characteristics = item["product"]["productCharacteristic"]
        assert characteristics == [
            {"name": "bandwidthMbps", "valueType": "integer", "value": 1000}
        ]
        # The installed-base reference (m-2077/m-2287): the lifecycle
        # actions (modify/delete) cite the seeded active entry — the same
        # shape as the delivered tpl-lifecycle-change-* templates; the
        # add-action templates carry no reference.
        if action in ("modify", "delete"):
            assert item["installedBaseReference"] == {
                "id": DEMO_INSTALLED_BASE_ACTIVE_ENTRY_ID,
                "inventoryType": "service",
            }
        else:
            assert "installedBaseReference" not in item
        # The delivered template shape: {{externalId}}, Site A/site-a,
        # customer-a, ba-acme.
        assert order["externalId"][0]["id"] == "{{externalId}}"
        assert order["place"] == [
            {
                "@type": "GeographicSite",
                "name": "Site A",
                "code": "site-a",
                "status": "active",
            }
        ]
        assert order["relatedParty"][0]["partyOrPartyRole"]["id"] == "customer-a"
        assert order["billingAccount"]["id"] == "ba-acme"
        revision = template_id.startswith("tpl-retired-revision")
        if revision:
            assert order["orderRelationship"] == [
                {"id": "{{relatedOrderId}}", "relationshipType": "supplements"}
            ]
        else:
            assert "orderRelationship" not in order

    scenarios = {s["name"]: s for s in seeded_env.list_scenarios()}
    assert len(scenarios) == 12
    for name in (
        "retired-disconnect",
        "retired-change",
        "retired-new-sales",
        "retired-revision",
        "retired-revision-rejected",
    ):
        assert name in scenarios
        assert (
            scenarios[name]["templateId"]
            == {
                "retired-disconnect": "tpl-retired-disconnect",
                "retired-change": "tpl-retired-change",
                "retired-new-sales": "tpl-retired-new-sales",
                "retired-revision": "tpl-retired-revision-modify",
                "retired-revision-rejected": "tpl-retired-revision-add",
            }[name]
        )
        assert scenarios[name]["injection"] == {"latencyMs": 0, "failureRate": 0}
    assert scenarios["retired-revision"]["requiresRelatedOrderId"] is True
    assert scenarios["retired-revision-rejected"]["requiresRelatedOrderId"] is True
    # The closed set the config validator accepts is exactly the twelve.
    assert len(SCENARIO_NAMES) == 12 == len(SCENARIO_SCRIPTS)
    for name in SCENARIO_NAMES:
        assert validate_scenario_name(name) == name


def test_update_is_idempotent_and_never_overwrites_operator_config(
    seeded_env: Any,
) -> None:
    lambda_handler({"RequestType": "Create"}, None)
    # An operator points the simulator somewhere and changes the scenario.
    seeded_env.put_config(
        {"scenario": "downstream-error", "targetUrl": "https://example.com"}
    )

    out = lambda_handler(
        {"RequestType": "Update", "PhysicalResourceId": "pid-operator"}, None
    )

    assert out["PhysicalResourceId"] == "pid-operator"
    assert out["Data"] == {
        "templatesSeeded": 0,
        "scenariosSeeded": 0,
        "agreementsSeeded": 0,
        "configCreated": False,
    }
    config = seeded_env.get_config()
    assert config is not None
    assert config["scenario"] == "downstream-error"
    assert config["targetUrl"] == "https://example.com"


def test_delete_is_a_noop_returning_the_physical_id(seeded_env: Any) -> None:
    lambda_handler({"RequestType": "Create"}, None)

    out = lambda_handler({"RequestType": "Delete", "PhysicalResourceId": "pid-1"}, None)

    # The seeded items are removed with the table on teardown — Delete must
    # not touch them.
    assert out == {"PhysicalResourceId": "pid-1"}
    assert seeded_env.get_config() is not None
    assert len(seeded_env.list_templates()) == len(SEED_TEMPLATES)
    assert len(seeded_env.list_agreements()) == len(SEED_AGREEMENTS)


def test_failure_raises_a_generic_error_without_internal_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Missing configuration (or any store failure) must surface as a generic
    # RuntimeError — the Provider framework puts the exception text in the
    # CloudFormation Reason, so no internal detail may leak there.
    monkeypatch.delenv("CPQ_STATE_TABLE_NAME", raising=False)

    with pytest.raises(RuntimeError) as excinfo:
        lambda_handler({"RequestType": "Create"}, None)

    assert "CPQ simulator seed failed" in str(excinfo.value)
    assert "CPQ_STATE_TABLE_NAME" not in str(excinfo.value)
    assert excinfo.value.__cause__ is None


# ===========================================================================
# Installed-base lifecycle change-order demo templates
# (add-installed-base-read-and-adopt, task 6.4)
# ===========================================================================


def test_lifecycle_change_order_templates_carry_the_installed_base_reference() -> None:
    """The three change-order demo templates: a change order referencing an
    active seeded entry (the accept path), one referencing an unknown entry
    (the 400 path), one referencing a terminated entry (the 400-state path) —
    each item carries the ``installedBaseReference`` (entry id + inventory
    type) under its lifecycle action."""
    from cpq_simulator.seed import (
        DEMO_INSTALLED_BASE_ACTIVE_ENTRY_ID,
        DEMO_INSTALLED_BASE_TERMINATED_ENTRY_ID,
        SEED_TEMPLATES,
    )

    active = SEED_TEMPLATES["tpl-lifecycle-change-active"]
    item = active["productOrder"]["productOrderItem"][0]
    assert item["action"] == "modify"
    assert item["installedBaseReference"] == {
        "id": DEMO_INSTALLED_BASE_ACTIVE_ENTRY_ID,
        "inventoryType": "service",
    }

    unknown = SEED_TEMPLATES["tpl-lifecycle-change-unknown"]
    item = unknown["productOrder"]["productOrderItem"][0]
    assert item["action"] == "modify"
    assert item["installedBaseReference"]["id"] == "ib-unknown-999"

    terminated = SEED_TEMPLATES["tpl-lifecycle-change-terminated"]
    item = terminated["productOrder"]["productOrderItem"][0]
    assert item["action"] == "delete"
    assert (
        item["installedBaseReference"]["id"] == DEMO_INSTALLED_BASE_TERMINATED_ENTRY_ID
    )


def test_migration_adoption_payload_has_fifty_entries() -> None:
    """The 50-entry migration adoption payload for the demo story: one
    adoptionBatch of 50 existing service entries (no product order, service
    order, orchestration plan or fulfillment instruction)."""
    from cpq_simulator.seed import SEED_TEMPLATES, _migration_adoption_payload

    template = SEED_TEMPLATES["tpl-adoption-migration-50"]
    assert "productOrder" not in template
    payload = template["adoptionBatch"]
    assert payload["@type"] == "AdoptionBatch"
    assert len(payload["entries"]) == 50
    entry = payload["entries"][0]
    assert entry["inventoryType"] == "service"
    assert entry["customerId"]
    assert entry["inventory"]["@type"] == "ServiceInventoryInput"
    # The payload builder is deterministic (the demo replays the same estate).
    assert _migration_adoption_payload(50) == payload


def test_adoption_template_seeds_and_reads_back(seeded_env: Any) -> None:
    """The adoption demo payload rides the template record (seeded + readable
    through the template endpoint)."""
    lambda_handler({"RequestType": "Create"}, None)
    item = seeded_env.get_template("tpl-adoption-migration-50")
    assert item is not None
    assert item["adoptionBatch"]["entries"]
    assert item.get("productOrder") is None


def test_every_modify_or_delete_template_names_an_installed_base_entry() -> None:
    """Order intake refuses a lifecycle item without a reference."""
    for template_id, template in SEED_TEMPLATES.items():
        order = template.get("productOrder") or {}
        for item in order.get("productOrderItem", []):
            if item["action"] in ("modify", "delete"):
                assert item.get("installedBaseReference"), template_id
