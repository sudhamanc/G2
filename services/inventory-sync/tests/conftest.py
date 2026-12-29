"""Test configuration for the inventory-sync suite.

Sets the environment the handlers read at import (``GALAXY_AUTH_*``) and the
TM-05 testing-import marker, and provides the fakes every handler test needs:
a verified-caller injector (the JWT wiring itself is proven in py-common), a
fake policy client, the in-memory DSQL (``fakedb.FakeDSQL``), a fake hub
publisher, a fake hub seam and the moto-backed idempotency table. No AWS
anywhere.
"""

from __future__ import annotations

import os
from typing import Any

import pytest

os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-test"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web,client-inventory-sync-m2m")
os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-test")
# Powertools needs a metrics namespace before the first add_metric
# serializes (the stack sets it in production).
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-test")

from fakedb import FakeDSQL, FakeDSQLProvider
from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult

from inventory_sync import deps
from inventory_sync.hub_adapter import ConnectorResult, PollResult


class FakePolicyClient:
    """Records decisions; returns a scripted decision or raises."""

    def __init__(
        self, decision: str = "ALLOW", raises: Exception | None = None
    ) -> None:
        self.decision = decision
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> IsAuthorizedResult:
        self.calls.append(
            {
                "policy_store_id": policy_store_id,
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
                "entities": entities,
            }
        )
        if self.raises is not None:
            raise self.raises
        return IsAuthorizedResult(decision=self.decision)


class FakePublisher:
    """Collects published envelopes; satisfies the ``Publisher`` protocol."""

    def __init__(self, *, raises: Exception | None = None) -> None:
        self.published: list[dict[str, Any]] = []
        self.raises = raises

    def publish(self, envelope: dict[str, Any]) -> None:
        if self.raises is not None:
            raise self.raises
        self.published.append(envelope)


class FakeSecrets:
    """The Secrets Manager fake: scripted secret values by id."""

    def __init__(self, secrets: dict[str, str] | None = None) -> None:
        self.secrets = secrets or {}
        self.calls: list[str] = []

    def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
        self.calls.append(SecretId)
        value = self.secrets.get(SecretId)
        if value is None:
            raise KeyError(SecretId)
        return {"SecretString": value}


class FakeHubSeam:
    """The hub seam fake: scripted invoke/poll results."""

    def __init__(
        self,
        *,
        invoke_result: ConnectorResult | None = None,
        poll_result: PollResult | None = None,
        invoke_raises: Exception | None = None,
    ) -> None:
        self.invoke_result = invoke_result
        self.poll_result = poll_result or PollResult(
            status="pending", data=None, confirmed_at=None
        )
        self.invoke_raises = invoke_raises
        self.invocations: list[dict[str, Any]] = []
        self.polls: list[dict[str, Any]] = []

    def invoke(
        self,
        *,
        system_id: str,
        operation: str,
        payload: dict[str, Any],
        idempotency_key: str,
        correlation_id: str,
    ) -> ConnectorResult:
        self.invocations.append(
            {
                "system_id": system_id,
                "operation": operation,
                "payload": payload,
                "idempotency_key": idempotency_key,
                "correlation_id": correlation_id,
            }
        )
        if self.invoke_raises is not None:
            raise self.invoke_raises
        if self.invoke_result is not None:
            return self.invoke_result
        return ConnectorResult(
            status="accepted",
            external_ref="inv-fake-000000",
            data=None,
            error=None,
        )

    def poll_status(
        self,
        *,
        system_id: str,
        operation: str,
        external_ref: str,
        correlation_id: str,
    ) -> PollResult:
        self.polls.append(
            {
                "system_id": system_id,
                "operation": operation,
                "external_ref": external_ref,
                "correlation_id": correlation_id,
            }
        )
        return self.poll_result


@pytest.fixture
def as_caller(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Inject a verified caller, bypassing JWT (the auth wiring is proven in
    py-common's test_auth/test_handler; here we test handler logic)."""

    def _set(caller: Caller | None) -> None:
        def fake_authenticate(event: Any, config: Any) -> Caller | None:
            if caller is not None:
                auth_module._current_caller.set(caller)
            return caller

        monkeypatch.setattr("galaxy_common.handler.authenticate", fake_authenticate)

    return _set


@pytest.fixture(scope="session")
def _moto_aws() -> Any:
    """One moto backend for the whole suite (a fresh ``mock_aws`` context per
    test costs ~50ms and dominated command-test runtime)."""
    from moto import mock_aws

    with mock_aws():
        yield


@pytest.fixture
def moto_table(_moto_aws: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A moto-backed idempotency table for full-handler command tests. The
    moto backend is session-scoped; the table is recreated per test (~1ms) so
    each test starts empty."""
    import boto3

    monkeypatch.setenv("IDEMPOTENCY_TABLE_NAME", "galaxy-idempotency-test")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "galaxy-inventory-sync-test")
    client = boto3.client("dynamodb", region_name="us-east-2")
    try:
        client.delete_table(TableName="galaxy-idempotency-test")
    except client.exceptions.ResourceNotFoundException:
        pass
    client.create_table(
        TableName="galaxy-idempotency-test",
        KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    yield "galaxy-idempotency-test"


@pytest.fixture(autouse=True)
def _reset_deps() -> Any:
    """Restore the production dependency seams after every test."""
    yield
    deps.reset()


@pytest.fixture
def db_conn() -> FakeDSQL:
    return FakeDSQL()


@pytest.fixture
def provider(db_conn: FakeDSQL) -> FakeDSQLProvider:
    fake = FakeDSQLProvider(db_conn)
    deps.set_provider(fake)
    return fake


@pytest.fixture
def vp() -> FakePolicyClient:
    client = FakePolicyClient()
    deps.set_vp_client(client)
    return client


@pytest.fixture
def publisher() -> FakePublisher:
    fake = FakePublisher()
    deps.set_publisher(fake)
    return fake


@pytest.fixture
def seam() -> FakeHubSeam:
    fake = FakeHubSeam()
    deps.set_hub_seam(fake)
    return fake


@pytest.fixture
def secrets() -> FakeSecrets:
    fake = FakeSecrets(
        {
            "galaxy/dev/inventory-sync/m2m-client-secret": "test-m2m-secret",
            "galaxy/dev/inventory-sync/callback-hmac": "test-receiver-secret",
        }
    )
    deps.set_secrets(fake)
    return fake


@pytest.fixture
def seeded_assignments(db_conn: FakeDSQL) -> FakeDSQL:
    """Seed the three assignments (product/service → the simulator registry
    entry, resource → NULL — the migration custom resource's seed)."""
    db_conn.seed(
        "inventory_assignment",
        [
            {
                "inventory_type": "product",
                "system_id": "inventory-simulator",
                "updated_at": "2026-12-06T17:00:00+00:00",
                "updated_by": "galaxy-admin",
            },
            {
                "inventory_type": "service",
                "system_id": "inventory-simulator",
                "updated_at": "2026-12-06T17:00:00+00:00",
                "updated_by": "galaxy-admin",
            },
            {
                "inventory_type": "resource",
                "system_id": None,
                "updated_at": "2026-12-06T17:00:00+00:00",
                "updated_by": None,
            },
        ],
    )
    return db_conn
