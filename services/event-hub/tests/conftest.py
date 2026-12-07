"""Test configuration for the event-hub suite.

Sets the environment the handlers read at import (``GALAXY_AUTH_*``) and the
TM-05 testing-import marker, and provides the fakes every handler test needs:
a verified-caller injector (the JWT wiring itself is proven in py-common), a
fake policy client, in-memory EventBridge and SQS fakes, and the in-memory
DSQL (``fakedb.FakeDSQL``). No AWS anywhere.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

import pytest
from botocore.exceptions import ClientError
from event_hub_fakedb import FakeDSQL, FakeDSQLProvider
from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from event_hub_principals import ADMIN, M2M_DEMO, M2M_OTHER, OPERATOR  # noqa: F401  (re-exported)

from event_hub import deps

os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-test"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web,client-m2m")
os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-test")
os.environ.setdefault("GALAXY_EVENT_BUS_NAME", "galaxy-events")
os.environ.setdefault("GALAXY_QUEUE_PREFIX", "galaxy-eventhub")

ACCOUNT_ID = "123456789012"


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


class FakeEventBridge:
    """In-memory EventBridge: rules + PutEvents recording, with a shared
    optional ``timeline`` list so tests can assert cross-client ordering."""

    def __init__(self, timeline: list[str] | None = None) -> None:
        self.rules: dict[str, dict[str, Any]] = {}
        self.put_events_calls: list[list[dict[str, Any]]] = []
        self.put_events_error: Exception | None = None
        self.put_events_failed_count = 0
        self.disabled: list[str] = []
        #: test-eh-3: every describe/disable call with the bus it targeted.
        self.rule_calls: list[dict[str, Any]] = []
        self._timeline = timeline

    def _mark(self, event: str) -> None:
        if self._timeline is not None:
            self._timeline.append(event)

    def put_events(self, *, entries: list[dict[str, Any]]) -> dict[str, Any]:
        self._mark("put_events")
        self.put_events_calls.append(entries)
        if self.put_events_error is not None:
            raise self.put_events_error
        return {"FailedEntryCount": self.put_events_failed_count, "Entries": []}

    def create_rule(
        self,
        *,
        name: str,
        event_bus_name: str,
        event_pattern: str,
        targets: list[dict[str, Any]],
        tags: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        self._mark(f"create_rule:{name}")
        if name in self.rules:
            raise ClientError(
                {
                    "Error": {
                        "Code": "ConflictException",
                        "Message": "Rule Already Exists",
                    }
                },
                "CreateRule",
            )
        self.rules[name] = {
            "EventBusName": event_bus_name,
            "EventPattern": event_pattern,
            "Targets": targets,
            "Tags": tags or {},
            "State": "ENABLED",
        }
        return {"RuleArn": f"arn:aws:events:us-east-2:{ACCOUNT_ID}:rule/{name}"}

    def describe_rule(self, *, name: str, event_bus_name: str) -> dict[str, Any]:
        # test-eh-3: record the bus — the rules live on the custom bus; a
        # missing EventBusName means EventBridge searches the default bus.
        self.rule_calls.append(
            {"op": "describe_rule", "name": name, "event_bus_name": event_bus_name}
        )
        if name not in self.rules:
            raise ClientError(
                {
                    "Error": {
                        "Code": "ResourceNotFoundException",
                        "Message": f"Rule {name} does not exist on EventBus {event_bus_name}",
                    }
                },
                "DescribeRule",
            )
        return dict(self.rules[name])

    def disable_rule(self, *, name: str, event_bus_name: str) -> dict[str, Any]:
        self._mark(f"disable_rule:{name}")
        self.rule_calls.append(
            {"op": "disable_rule", "name": name, "event_bus_name": event_bus_name}
        )
        self.disabled.append(name)
        if name in self.rules:
            self.rules[name]["State"] = "DISABLED"
        return {}


class FakeSqs:
    """In-memory SQS: queues with attributes + tags, messages, deletion and
    send recording."""

    def __init__(self, timeline: list[str] | None = None) -> None:
        self.queues: dict[str, dict[str, Any]] = {}
        self.deleted: list[str] = []
        self.delete_error: Exception | None = None
        #: queue name → received-but-not-deleted messages (DLQ simulation).
        self.messages: dict[str, list[dict[str, Any]]] = {}
        #: every SendMessage (the redrive path records here).
        self.sent: list[dict[str, Any]] = []
        self.send_error: Exception | None = None
        #: receipt handle → monotonic visibility expiry (rc-1: a message
        #: received with visibility_timeout > 0 is hidden until it expires).
        self.hidden: dict[str, float] = {}
        #: every ReceiveMessage call (the rc-1 regression test asserts the
        #: view receives use visibility_timeout=0 and the redrive search 30).
        self.receive_calls: list[dict[str, Any]] = []
        self._timeline = timeline

    def _mark(self, event: str) -> None:
        if self._timeline is not None:
            self._timeline.append(event)

    @staticmethod
    def _url(queue_name: str) -> str:
        return f"https://sqs.us-east-2.amazonaws.com/{ACCOUNT_ID}/{queue_name}"

    @staticmethod
    def _name(queue_url: str) -> str:
        return queue_url.rsplit("/", 1)[-1]

    def seed_queue(
        self,
        queue_name: str,
        *,
        attributes: dict[str, str] | None = None,
        tags: dict[str, str] | None = None,
    ) -> None:
        """Pre-provision a queue (the consumer-stack pattern)."""
        self.queues[queue_name] = {
            "url": self._url(queue_name),
            "attributes": dict(attributes or {}),
            "tags": dict(tags or {}),
        }

    def seed_messages(self, queue_name: str, messages: list[dict[str, Any]]) -> None:
        """Seed messages sitting in a queue (the DLQ view)."""
        self.messages.setdefault(queue_name, []).extend(messages)

    def message(
        self,
        message_id: str,
        body: dict[str, Any] | str,
        *,
        receipt_handle: str | None = None,
        message_attributes: dict[str, Any] | None = None,
        receive_count: str = "5",
    ) -> dict[str, Any]:
        """Build one SQS message record (the receive_message shape)."""
        return {
            "MessageId": message_id,
            "ReceiptHandle": receipt_handle or f"rh-{message_id}",
            "Body": body if isinstance(body, str) else json.dumps(body),
            "MessageAttributes": message_attributes or {},
            "Attributes": {
                "ApproximateReceiveCount": receive_count,
                "ApproximateFirstReceiveTimestamp": "1764842460000",
            },
        }

    def create_queue(
        self,
        *,
        queue_name: str,
        attributes: dict[str, str] | None = None,
        tags: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        self._mark(f"create_queue:{queue_name}")
        if queue_name not in self.queues:
            self.queues[queue_name] = {
                "url": self._url(queue_name),
                "attributes": dict(attributes or {}),
                "tags": dict(tags or {}),
            }
        # Ensure-idempotent: an existing queue returns its URL unchanged.
        return {"QueueUrl": self._url(queue_name)}

    def get_queue_url(self, *, queue_name: str) -> dict[str, Any]:
        if queue_name not in self.queues:
            raise ClientError(
                {
                    "Error": {
                        "Code": "AWS.SimpleQueueService.NonExistentQueue",
                        "Message": "The specified queue does not exist for this wsdl/API.",
                    }
                },
                "GetQueueUrl",
            )
        return {"QueueUrl": self._url(queue_name)}

    def get_queue_attributes(
        self, *, queue_url: str, attribute_names: list[str]
    ) -> dict[str, Any]:
        queue = self.queues[self._name(queue_url)]
        attributes = {
            key: value
            for key, value in queue["attributes"].items()
            if key in attribute_names
        }
        return {"Attributes": attributes}

    def set_queue_attributes(
        self, *, queue_url: str, attributes: dict[str, str]
    ) -> dict[str, Any]:
        self._mark(f"set_queue_attributes:{self._name(queue_url)}")
        self.queues[self._name(queue_url)]["attributes"].update(attributes)
        return {}

    def delete_queue(self, *, queue_url: str) -> dict[str, Any]:
        if self.delete_error is not None:
            raise self.delete_error
        name = self._name(queue_url)
        self._mark(f"delete_queue:{name}")
        self.queues.pop(name, None)
        self.deleted.append(name)
        return {}

    def list_queue_tags(self, *, queue_url: str) -> dict[str, Any]:
        return {"Tags": dict(self.queues[self._name(queue_url)]["tags"])}

    def receive_message(
        self,
        *,
        queue_url: str,
        max_number_of_messages: int = 10,
        wait_time_seconds: int = 1,
        visibility_timeout: int = 30,
    ) -> dict[str, Any]:
        # Receive-without-delete with SQS visibility semantics (rc-1): a
        # message received with visibility_timeout > 0 is HIDDEN from
        # subsequent receives until the window expires; visibility_timeout=0
        # keeps it immediately re-visible (the DLQ view's receive). The
        # redrive path deletes explicitly by receipt handle.
        self.receive_calls.append(
            {"queue_url": queue_url, "visibility_timeout": visibility_timeout}
        )
        now = time.monotonic()
        name = self._name(queue_url)
        visible = [
            m
            for m in self.messages.get(name, [])
            if self.hidden.get(str(m.get("ReceiptHandle", "")), 0.0) <= now
        ]
        batch = visible[:max_number_of_messages]
        if visibility_timeout > 0:
            for message in batch:
                self.hidden[str(message.get("ReceiptHandle", ""))] = (
                    now + visibility_timeout
                )
        return {"Messages": batch} if batch else {}

    def send_message(
        self,
        *,
        queue_url: str,
        message_body: str,
        message_attributes: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self.send_error is not None:
            raise self.send_error
        self._mark(f"send_message:{self._name(queue_url)}")
        self.sent.append(
            {
                "queue_url": queue_url,
                "body": message_body,
                "attributes": message_attributes,
            }
        )
        return {"MessageId": "new-message-id"}

    def delete_message(self, *, queue_url: str, receipt_handle: str) -> dict[str, Any]:
        name = self._name(queue_url)
        self.messages[name] = [
            m
            for m in self.messages.get(name, [])
            if m.get("ReceiptHandle") != receipt_handle
        ]
        self.hidden.pop(receipt_handle, None)
        return {}


@pytest.fixture(autouse=True)
def _reset_deps() -> Any:
    deps.reset()
    yield
    deps.reset()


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


@pytest.fixture(autouse=True)
def vp() -> FakePolicyClient:
    # Autouse: every hub operation takes a fail-closed Cedar decision; the
    # fake keeps the suite off real AWS even for tests that only assert the
    # decision was NOT made (they check ``vp.calls``).
    client = FakePolicyClient()
    deps.set_vp_client(client)
    return client


@pytest.fixture
def dsql() -> FakeDSQL:
    conn = FakeDSQL()
    deps.set_provider(FakeDSQLProvider(conn))
    return conn


@pytest.fixture
def sqs() -> FakeSqs:
    client = FakeSqs()
    deps.set_sqs(client)
    return client


@pytest.fixture
def events() -> FakeEventBridge:
    client = FakeEventBridge()
    deps.set_events(client)
    return client


@pytest.fixture(autouse=True)
def account_id() -> str:
    deps.set_account_id(ACCOUNT_ID)
    return ACCOUNT_ID


@pytest.fixture
def moto_table(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A moto-backed idempotency table for full-handler command tests."""
    import boto3
    from moto import mock_aws

    monkeypatch.setenv("IDEMPOTENCY_TABLE_NAME", "galaxy-idempotency-test")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "galaxy-event-hub-test")
    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName="galaxy-idempotency-test",
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield "galaxy-idempotency-test"
