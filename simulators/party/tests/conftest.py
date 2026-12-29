"""Test configuration for the party simulator suite.

Sets the TM-05 testing-import marker and provides a moto-backed
``party-simulator-state`` table (the CPQ-simulator store pattern). No AWS
anywhere.
"""

from __future__ import annotations

import os
from typing import Any

import pytest

os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-test"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-party-simulator-test")
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-test")
os.environ.setdefault("IDEMPOTENCY_TABLE_NAME", "galaxy-idempotency-test")

TABLE = "party-simulator-state-test"


@pytest.fixture(scope="session")
def _moto_aws() -> Any:
    """One moto backend for the whole suite (a fresh ``mock_aws`` context per
    test costs ~50ms and dominated store-fixture runtime)."""
    from moto import mock_aws

    with mock_aws():
        yield


@pytest.fixture
def store(_moto_aws: Any) -> Any:
    """A moto-backed ``PartySimulatorStore`` on a fresh table (the moto
    backend is session-scoped; the table is recreated per test)."""
    import boto3

    from party_simulator.store import PartySimulatorStore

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
    yield PartySimulatorStore(TABLE)
