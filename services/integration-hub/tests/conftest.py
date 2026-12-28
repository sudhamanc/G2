"""Shared test fixtures for the integration-hub suites (design §10).

One ``hub_env`` fixture wires every seam to a fake/mocked dependency:

- DSQL → :class:`tests.fakedb.FakeDSQL` (the group-2 in-memory fake);
- DynamoDB (correlation + rate-limit + idempotency) → moto;
- Secrets Manager → a fake client over an in-memory dict;
- S3 → moto;
- SQS / EventBridge → moto;
- Verified Permissions → a fake allow/deny/unavailable client;
- the SSRF resolver → a stub resolving every test host to a public IP;
- the caller-delivery poster → an in-memory recorder.
"""

from __future__ import annotations

import socket
from collections.abc import Iterator
from typing import Any

import boto3
import pytest

from integration_hub import deps
from integration_hub.config import HubConfig
from integration_hub.correlation import CorrelationStore
from integration_hub.ratelimit import TokenBucket
from tests.fakedb import FakeDSQL, FakeProvider

REGION = "us-east-2"
ACCOUNT = "123456789012"
CORR_TABLE = "galaxy-hub-callback-correlation-test"
RATE_TABLE = "galaxy-hub-rate-limit-test"
IDEM_TABLE = "galaxy-idempotency-test"
BUCKET = "galaxy-dev-integration-hub-openapi-test"

PUBLIC_IP = "93.184.216.34"


def public_resolver(host: str, port: int) -> list[tuple[Any, ...]]:
    """Every test host resolves to one public address."""
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port))]


class FakeSecrets:
    """An in-memory Secrets Manager client (values never logged)."""

    def __init__(self, secrets: dict[str, str] | None = None) -> None:
        self.secrets = secrets or {}
        self.calls: list[str] = []

    def get_secret_value(self, *, SecretId: str) -> dict[str, Any]:
        self.calls.append(SecretId)
        if SecretId not in self.secrets:
            from botocore.exceptions import ClientError

            raise ClientError(
                {
                    "Error": {
                        "Code": "ResourceNotFoundException",
                        "Message": "not found",
                    }
                },
                "GetSecretValue",
            )
        return {"SecretString": self.secrets[SecretId]}


class FakeVP:
    """A fake Verified Permissions client: allow / deny / unavailable."""

    def __init__(self, decision: str = "ALLOW") -> None:
        self.decision = decision
        self.calls: list[dict[str, Any]] = []

    def is_authorized(self, **kwargs: Any) -> Any:
        from galaxy_common.policy import IsAuthorizedResult

        self.calls.append(kwargs)
        if self.decision == "UNAVAILABLE":
            raise RuntimeError("VP unavailable")
        return IsAuthorizedResult(decision=self.decision)


class PosterRecorder:
    """Records the signed completion POSTs (the delivery fast path)."""

    def __init__(self, *, status: int = 200) -> None:
        self.status = status
        self.posts: list[tuple[str, bytes, dict[str, str]]] = []

    def __call__(
        self, url: str, body: bytes, headers: dict[str, str]
    ) -> tuple[int, bytes]:
        self.posts.append((url, body, headers))
        return self.status, b"{}"


@pytest.fixture(scope="session")
def _moto_aws() -> Any:
    """One moto backend for the whole suite (a fresh ``mock_aws`` context per
    test costs ~50ms and dominated hub_env test runtime)."""
    from moto import mock_aws

    with mock_aws():
        yield


@pytest.fixture
def hub_env(
    _moto_aws: Any, monkeypatch: pytest.MonkeyPatch
) -> Iterator[dict[str, Any]]:
    """The fully-faked hub environment (moto for the AWS data planes). The
    moto backend is session-scoped; the tables/bucket are recreated per test
    (~few ms) so each test starts empty."""
    from botocore.exceptions import ClientError

    ddb = boto3.resource("dynamodb", region_name=REGION)
    client = ddb.meta.client
    for table_name in (CORR_TABLE, RATE_TABLE, IDEM_TABLE):
        try:
            client.delete_table(TableName=table_name)
        except client.exceptions.ResourceNotFoundException:
            pass
    corr = ddb.create_table(
        TableName=CORR_TABLE,
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    rate = ddb.create_table(
        TableName=RATE_TABLE,
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    ddb.create_table(
        TableName=IDEM_TABLE,
        KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    bucket = boto3.resource("s3", region_name=REGION).Bucket(BUCKET)
    try:
        bucket.objects.all().delete()
        bucket.delete()
    except ClientError:
        pass
    boto3.client("s3", region_name=REGION).create_bucket(
        Bucket=BUCKET,
        CreateBucketConfiguration={"LocationConstraint": REGION},
    )

    db = FakeDSQL()
    secrets = FakeSecrets()
    vp = FakeVP()
    poster = PosterRecorder()

    deps.reset()
    deps.set_provider(FakeProvider(db))
    deps.set_correlation_table(corr)
    deps.set_rate_limit_table(rate)
    deps.set_secrets_client(secrets)
    deps.set_vp_client(vp)
    deps.set_poster(poster)
    deps.set_resolver(public_resolver)
    deps.set_config(
        HubConfig(
            correlation_table=CORR_TABLE,
            rate_limit_table=RATE_TABLE,
            openapi_bucket=BUCKET,
            aws_region=REGION,
            aws_account_id=ACCOUNT,
        )
    )
    monkeypatch.setenv("IDEMPOTENCY_TABLE_NAME", IDEM_TABLE)
    monkeypatch.setenv("GALAXY_VP_POLICY_STORE_ID", "store-test")

    yield {
        "db": db,
        "secrets": secrets,
        "vp": vp,
        "poster": poster,
        "corr": corr,
        "rate": rate,
    }
    deps.reset()


def seed_system(
    db: FakeDSQL,
    *,
    system_id: str = "cosmos",
    base_url: str = "https://cosmos-sim.test",
    operations: list[dict[str, Any]] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    """Seed a live registry row directly (test setup)."""
    row: dict[str, Any] = {
        "id": system_id,
        "name": "Cosmos",
        "description": None,
        "kind": "fulfillment",
        "mode": "simulator",
        "base_url": base_url,
        "auth": {"type": "none"},
        "callback": {"mode": "webhook", "verification": "hmac-sha256"},
        "timeouts": {"connectMs": 3000, "readMs": 15000},
        "retry": {
            "maxAttempts": 5,
            "initialInterval": "PT2S",
            "backoffCoefficient": 2.0,
            "maxInterval": "PT5M",
        },
        "rate_limit": {"requestsPerSecond": 10, "burst": 20},
        "operations": operations
        if operations is not None
        else [
            {
                "name": "activateService",
                "method": "POST",
                "path": "/services/activations",
                "completion": "callback",
                "externalRefPath": "$.activationId",
            }
        ],
        "health": {"path": "/health", "intervalMinutes": 5},
        "queue": None,
    }
    row.update(overrides)
    db.seed("hub_system", row)
    return row


def seed_caller(
    db: FakeDSQL,
    *,
    component: str = "inventory-sync",
    client_id: str = "caller-client-1",
    mode: str = "http",
    callback_url: str | None = "https://inventory-sync.test/callbacks/inventory-sync",
    receiver_secret_arn: str | None = "galaxy/dev/inventory-sync/callback-hmac",
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "component": component,
        "client_id": client_id,
        "mode": mode,
        "callback_url": callback_url,
        "receiver_secret_arn": receiver_secret_arn,
        "function_arn": None,
        "enabled": True,
    }
    db.seed("hub_caller", row)
    return row


def seed_mapping(
    db: FakeDSQL,
    *,
    mapping_id: str,
    system_id: str = "cosmos",
    direction: str = "request",
    status: str = "active",
    expression: str = "$",
    version: int = 1,
) -> None:
    db.seed(
        "hub_mapping",
        {
            "id": mapping_id,
            "version": version,
            "system_id": system_id,
            "direction": direction,
            "status": status,
            "expression": expression,
            "description": None,
            "created_by": "tester",
        },
    )


def make_store(table: Any) -> CorrelationStore:
    return CorrelationStore(table=table, ttl_days=7)


def make_bucket(table: Any) -> TokenBucket:
    return TokenBucket(table=table)
