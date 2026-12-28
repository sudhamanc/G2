"""Test configuration for the service-catalog suite.

Opts in to the TEST-ONLY ``galaxy_common.testing`` fakes (TM-05), sets the
environment the handlers read at import, and provides the ``api`` fixture: the
real router and handlers driven with an injected verified caller, a fake policy
client, the in-memory work-function store and a moto idempotency table — no AWS.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from typing import Any

import pytest

os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-test"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web,client-service-catalog-m2m")
os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-test")
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-service-catalog-test")

from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from galaxy_common.testing import make_api_event
from memstore import MemStore, RecordingSink, install
from sc_fakedb import FakeDSQL, FakeDSQLProvider
from service_catalog_fakedb import Provider, ScriptedDB
from service_catalog_principals import SERVICE_DESIGNER

from service_catalog import deps, router

BASE = "/tmf-api/serviceCatalogManagement/v5"


class FakePolicyClient:
    """Records decisions; returns a scripted decision or raises."""

    def __init__(
        self, decision: str = "ALLOW", raises: Exception | None = None
    ) -> None:
        self.decision, self.raises = decision, raises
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
                "principal": principal,
                "action": action,
                "resource": resource,
                # Recorded for the TM-01 context pins (board m-2423/m-2428):
                # the authoring evaluations carry context.environment.
                "context": context,
            }
        )
        if self.raises is not None:
            raise self.raises
        return IsAuthorizedResult(decision=self.decision)


class Api:
    """Drives the router like API Gateway would and decodes the proxy response."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, store: MemStore, sink: RecordingSink
    ) -> None:
        self._monkeypatch = monkeypatch
        self.store, self.sink = store, sink
        self.vp = FakePolicyClient()
        self.catalog: Any = None
        deps.set_vp_client(self.vp)
        self.as_caller(SERVICE_DESIGNER)

    def as_caller(self, caller: Caller | None) -> None:
        def fake_authenticate(event: Any, config: Any) -> Caller | None:
            if caller is not None:
                auth_module._current_caller.set(caller)
            return caller

        self._monkeypatch.setattr(
            "galaxy_common.handler.authenticate", fake_authenticate
        )

    def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        query: str = "",
        headers: dict[str, str] | None = None,
        raw_body: str | None = None,
    ) -> tuple[int, Any, dict[str, str]]:
        event = make_api_event(
            method=method,
            path=path if path.startswith("/") else f"{BASE}/{path}",
            headers=headers,
            body=raw_body if raw_body is not None else body,
            query_string=query,
        )
        result = router.handler(event, None)
        payload = json.loads(result["body"]) if result.get("body") else None
        return result["statusCode"], payload, result["headers"]


@pytest.fixture(autouse=True)
def _reset_deps() -> Iterator[None]:
    deps.reset()
    yield
    deps.reset()


@pytest.fixture
def store() -> MemStore:
    return MemStore()


@pytest.fixture(scope="session")
def _moto_aws() -> Any:
    """One moto backend for the whole suite (a fresh ``mock_aws`` context per
    test costs ~50ms and dominated command-test runtime)."""
    from moto import mock_aws

    with mock_aws():
        yield


@pytest.fixture
def api(
    _moto_aws: Any, monkeypatch: pytest.MonkeyPatch, store: MemStore
) -> Iterator[Api]:
    """The full handler stack over an in-memory store with a moto idempotency table."""
    import boto3

    monkeypatch.setenv("IDEMPOTENCY_TABLE_NAME", "galaxy-idempotency-test")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "galaxy-service-catalog-test")
    sink = RecordingSink()
    install(monkeypatch, store)
    deps.set_provider(Provider(ScriptedDB()))
    deps.set_sink(sink)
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
    yield Api(monkeypatch, store, sink)


# --------------------------------------------------------------------------
# Promotion / sweep fixtures (add-catalog-effective-dates-and-promotion):
# the real router + handlers over the in-memory SQL engine (``sc_fakedb``) —
# no MemStore patching, so the real repository/promotions/sweep SQL runs with
# read-your-write semantics and transactional rollback. Mirrors the
# product-catalog suite's fixture set.
# --------------------------------------------------------------------------


class FakePublisher:
    """Collects published envelopes; satisfies the ``Publisher`` protocol."""

    def __init__(self, raises: Exception | None = None) -> None:
        self.published: list[dict[str, Any]] = []
        self.raises = raises

    def publish(self, envelope: dict[str, Any]) -> None:
        if self.raises is not None:
            raise self.raises
        self.published.append(envelope)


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


@pytest.fixture
def vp() -> FakePolicyClient:
    client = FakePolicyClient()
    deps.set_vp_client(client)
    return client


@pytest.fixture
def dsql() -> FakeDSQL:
    conn = FakeDSQL()
    deps.set_provider(FakeDSQLProvider(conn))
    return conn


@pytest.fixture
def publisher() -> FakePublisher:
    client = FakePublisher()
    deps.set_publisher(client)
    return client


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
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "galaxy-service-catalog-test")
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
