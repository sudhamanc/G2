"""Test configuration for the CPQ simulator suite.

Sets the environment the handlers read at import (region, fake credentials,
service name, auth config) and provides the ``api`` fixture: the real router
and handlers driven with **real RS256 JWTs** verified against a fake JWKS
client, a moto-backed run-state store, a fake target client, a fake token
provider and fake async-channel clients — no AWS, no network.

The shared helpers (tokens, principals, fakes, the ``Api`` driver) live in
:mod:`cpq_testkit` — a uniquely-named module so this suite and the
order-intake-stub suite can be collected in one pytest run.
"""

from __future__ import annotations

import os
from typing import Any

os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-cpq-simulator-test")
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-cpq-simulator-test")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-test"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web")
os.environ.setdefault(
    "GALAXY_AUTH_JWKS_URL",
    "https://cognito-idp.us-east-2.amazonaws.com/pool-test/.well-known/jwks.json",
)
os.environ.setdefault("IDEMPOTENCY_TABLE_NAME", "galaxy-idempotency-test")

import pytest
from cpq_testkit import (
    AGREEMENT_API_KEY,
    IDEMPOTENCY_TABLE,
    JWKS_URL,
    STATE_TABLE,
    Api,
    FakeEvents,
    FakeJWKSClient,
    FakeSecrets,
    FakeSQS,
    FakeTargetClient,
)
from galaxy_common import auth as auth_module

from cpq_simulator import deps, router
from cpq_simulator.store import CpqSimulatorStore


@pytest.fixture(scope="session", autouse=True)
def _install_fake_jwks() -> None:
    auth_module.reset_jwks_resolvers()
    auth_module._RESOLVERS[JWKS_URL] = auth_module._JwksResolver(
        JWKS_URL, client_factory=lambda url: FakeJWKSClient()
    )


@pytest.fixture(autouse=True)
def _reset_deps() -> Any:
    deps.reset()
    router.reset_api_key_cache()
    yield
    deps.reset()
    router.reset_api_key_cache()


@pytest.fixture(scope="session")
def _moto_aws() -> Any:
    """One moto backend for the whole suite (a fresh ``mock_aws`` context per
    test costs ~50ms and dominated api-fixture runtime)."""
    from moto import mock_aws

    with mock_aws():
        yield


@pytest.fixture
def api(_moto_aws: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The full handler stack over moto tables with fakes for every seam. The
    moto backend is session-scoped; the tables are recreated per test (~ms) so
    each test starts empty."""
    import boto3

    dynamodb = boto3.resource("dynamodb", region_name="us-east-2")
    client = dynamodb.meta.client
    for table_name in (STATE_TABLE, IDEMPOTENCY_TABLE):
        try:
            client.delete_table(TableName=table_name)
        except client.exceptions.ResourceNotFoundException:
            pass
    dynamodb.create_table(
        TableName=STATE_TABLE,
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
        TableName=IDEMPOTENCY_TABLE,
        KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    deps.set_store(CpqSimulatorStore(STATE_TABLE))
    target = FakeTargetClient()
    deps.set_target_client(target)
    deps.set_token_provider(lambda: "SENTINEL-TOKEN")
    # The agreement read surface's API key (the router reads it from
    # Secrets Manager via deps.get_secrets(); the fake returns the test key).
    deps.set_secrets(FakeSecrets(AGREEMENT_API_KEY))
    sqs = FakeSQS()
    deps.set_sqs(sqs)
    events = FakeEvents()
    deps.set_events(events)
    deps.set_sleep(lambda _seconds: None)
    # The SSRF guard's DNS seam: every hostname resolves to a public
    # address (the guard's range checks still run on the answer).
    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda host, port, *args, **kwargs: [
            (2, 1, 6, "", ("93.184.216.34", port or 443))
        ],
    )
    yield Api(), target, sqs, events, dynamodb
