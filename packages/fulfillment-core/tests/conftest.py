"""Shared fixtures: a moto-backed state table, the dependency seams and the
seeded config (test infrastructure for the fulfillment-core unit tests)."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from urllib.error import HTTPError

import boto3
import pytest
from moto import mock_aws

from fulfillment_core import deps
from fulfillment_core.profile import VendorProfile, WorkTypeDef
from fulfillment_core.seed_data import default_config
from fulfillment_core.store import FulfillmentStore

TABLE = "fulfillment-core-test-state"


def create_state_table(resource: Any, name: str = TABLE) -> Any:
    """The simulator-state table shape (design §2): pk/sk STRING, GSI1
    ``records-by-time``, GSI2 ``callbacks-due``, on-demand."""
    resource.create_table(
        TableName=name,
        KeySchema=[
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
            {"AttributeName": "GSI1PK", "AttributeType": "S"},
            {"AttributeName": "GSI1SK", "AttributeType": "S"},
            {"AttributeName": "GSI2PK", "AttributeType": "S"},
            {"AttributeName": "GSI2SK", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "records-by-time",
                "KeySchema": [
                    {"AttributeName": "GSI1PK", "KeyType": "HASH"},
                    {"AttributeName": "GSI1SK", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            },
            {
                "IndexName": "callbacks-due",
                "KeySchema": [
                    {"AttributeName": "GSI2PK", "KeyType": "HASH"},
                    {"AttributeName": "GSI2SK", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            },
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    return resource.Table(name)


class FakeSecrets:
    """The Secrets Manager seam (values never leave the test)."""

    def __init__(self, values: dict[str, str] | None = None) -> None:
        self.values = values or {}
        self.calls: list[str] = []

    def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
        self.calls.append(SecretId)
        if SecretId not in self.values:
            raise KeyError(SecretId)
        return {"SecretString": self.values[SecretId]}


class FakeSQS:
    """The callback-lane SQS seam (records the enqueued messages)."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def send_message(self, **kwargs: Any) -> dict[str, Any]:
        self.sent.append(kwargs)
        return {"MessageId": f"msg-{len(self.sent)}"}


class FakeResponse:
    def __init__(self, status: int) -> None:
        self.status = status

    def __enter__(self) -> FakeResponse:  # noqa: PYI034
        return self

    def __exit__(self, *args: object) -> None:
        return None


class FakeOpener:
    """The callback HTTP transport seam: answers with a scripted status or
    raises a scripted network error."""

    def __init__(self, *, status: int = 200, error: Exception | None = None) -> None:
        self.status = status
        self.error = error
        self.requests: list[Any] = []

    def open(self, request: Any, timeout: float | None = None) -> FakeResponse:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        if self.status >= 400:
            raise HTTPError(
                request.full_url,
                self.status,
                "error",
                {},
                None,  # type: ignore[arg-type]
            )
        return FakeResponse(self.status)


#: The shared test profile and work type (the Cosmos voice — the conformance
#: suite runs the same engine against both shells' profiles).
DEFINITION = WorkTypeDef(
    name="ott-security-activation",
    kind="activate",
    service_category="ott-security",
    status_progression=("pending", "received", "in-progress", "completed"),
    step_durations_ms=(0, 2000, 5000, 9000),
    description="test",
)

PROFILE = VendorProfile(
    system_id="cosmos",
    resource_name="workOrder",
    collection_key="workOrders",
    cancel_collection_key="workOrderCancellations",
    id_prefix="wo-",
    status_vocabulary=(
        "pending",
        "received",
        "scheduled",
        "in-progress",
        "completed",
        "failed",
        "cancelled",
    ),
    failure_error_code="FULFILLMENT_FAILED",
    work_types=(DEFINITION,),
)

BODY = {
    "workType": "ott-security-activation",
    "orderItemRef": "oi-1",
    "siteRef": "site-a",
    "parameters": {"package": "security-pro"},
}


@pytest.fixture
def seeded_profile(store: Any) -> Any:
    """The store with the test work type seeded."""
    store.put_worktype(
        {
            "name": DEFINITION.name,
            "kind": DEFINITION.kind,
            "serviceCategory": DEFINITION.service_category,
            "statusProgression": list(DEFINITION.status_progression),
            "stepDurationsMs": list(DEFINITION.step_durations_ms),
            "description": DEFINITION.description,
        }
    )
    return store


@pytest.fixture(scope="session")
def _moto_aws() -> Any:
    """One moto backend for the whole suite (a fresh ``mock_aws`` context per
    test costs ~50ms and dominated store-fixture runtime)."""
    with mock_aws():
        yield


@pytest.fixture
def store(_moto_aws: Any) -> Any:
    """A moto-backed store seeded with the default config (the moto backend is
    session-scoped; the state table is recreated per test)."""
    resource = boto3.resource("dynamodb", region_name="us-east-2")
    client = resource.meta.client
    try:
        client.delete_table(TableName=TABLE)
    except client.exceptions.ResourceNotFoundException:
        pass
    create_state_table(resource)
    fulfillment_store = FulfillmentStore(TABLE, resource=resource)
    fulfillment_store.put_config_if_absent(default_config())
    deps.set_store(fulfillment_store)
    yield fulfillment_store
    deps.reset()


@pytest.fixture
def secrets() -> FakeSecrets:
    client = FakeSecrets(
        {
            "galaxy/dev/cosmos-simulator/api-key": "test-api-key",
            "galaxy/dev/integration-hub/registry/cosmos/callback-hmac": "test-hmac-secret",
        }
    )
    deps.set_secrets(client)
    yield client
    deps.reset()


@pytest.fixture
def sqs() -> FakeSQS:
    client = FakeSQS()
    deps.set_sqs(client)
    yield client
    deps.reset()


@pytest.fixture
def fixed_clock() -> Callable[[int], None]:
    """Pin the epoch-millis clock (the determinism tests)."""

    def _set(now_ms: int) -> None:
        deps.set_clock(lambda: now_ms)

    return _set


def api_event(
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: Any = None,
    query: str = "",
) -> dict[str, Any]:
    """Build an API Gateway HTTP API v2 proxy event."""
    event: dict[str, Any] = {
        "requestContext": {"http": {"method": method, "path": path}},
        "headers": headers or {},
        "rawQueryString": query,
    }
    if body is not None:
        event["body"] = json.dumps(body)
    return event
