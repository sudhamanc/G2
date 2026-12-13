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
from moto import mock_aws

from cpq_simulator.domain import SEVEN_SCENARIOS
from cpq_simulator.seed import (
    SEED_AGREEMENTS,
    SEED_PHYSICAL_RESOURCE_ID,
    SEED_TEMPLATES,
    lambda_handler,
)
from cpq_simulator.store import CpqSimulatorStore

TABLE = "cpq-simulator-state-test"


@pytest.fixture
def seeded_env(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A moto state table + the ``CPQ_STATE_TABLE_NAME`` the handler reads."""
    with mock_aws():
        dynamodb = boto3.resource("dynamodb", region_name="us-east-2")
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
        "scenariosSeeded": len(SEVEN_SCENARIOS),
        "agreementsSeeded": len(SEED_AGREEMENTS),
        "configCreated": True,
    }
    # The seeded state is actually in the table.
    assert seeded_env.get_config() is not None
    assert len(seeded_env.list_templates()) == len(SEED_TEMPLATES)
    assert len(seeded_env.list_scenarios()) == len(SEVEN_SCENARIOS)
    assert len(seeded_env.list_agreements()) == len(SEED_AGREEMENTS)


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
