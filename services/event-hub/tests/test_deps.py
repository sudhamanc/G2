"""Unit tests for the ``deps.py`` boto3 adapter layer (fix-event-hub-followups 6.3).

The service suite drives the domain code through the scriptable in-memory
fakes, so the adapters that translate the snake_case protocol onto boto3's
camelCase API — including the methods task 3.1 added
(``delete_rule``, ``put_targets``, ``remove_targets``, ``list_rules``,
``list_tags_for_resource``) — were only exercised against real AWS. These
tests pin the translation with a recording stub client:

- the test-eh-3 lesson: every rule call passes ``EventBusName`` (the custom
  bus — without it EventBridge searches the default bus and every unregister
  500'd);
- the SQS ``tags`` (lowercase) vs EventBridge ``Tags`` ({Key, Value} list)
  split — a capital ``Tags`` on create_queue is a botocore ParamValidationError;
- the lazy production seams (``get_events`` / ``get_sqs`` / ``get_account_id``
  / ``get_secrets`` / ``get_ddb`` / ``get_token_provider``) build the real
  boto3 clients without any network call (client construction is offline;
  the STS path runs under moto).
"""

from __future__ import annotations

from typing import Any, cast

import pytest
from moto import mock_aws

from event_hub import config, deps


class RecordingClient:
    """A boto3 stub that records every call and returns a canned response."""

    def __init__(self, responses: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._responses = responses or {}

    def __getattr__(self, name: str) -> Any:
        def call(**kwargs: Any) -> Any:
            self.calls.append((name, kwargs))
            return self._responses.get(name, {})

        return call

    def last(self, name: str) -> dict[str, Any]:
        matching = [kwargs for op, kwargs in self.calls if op == name]
        assert matching, f"no call to {name}"
        return matching[-1]


# ---------------------------------------------------------------------------
# Boto3EventBusClient — the translation the test-eh-3 lesson lives in
# ---------------------------------------------------------------------------


def test_event_bus_client_passes_event_bus_name_on_every_rule_call() -> None:
    """test-eh-3: describe/delete/put/remove/list all target the CUSTOM bus —
    omitting ``EventBusName`` makes EventBridge search the default bus."""
    client = RecordingClient()
    adapter = deps.Boto3EventBusClient(client)

    adapter.describe_rule(name="r", event_bus_name="galaxy-events")
    assert client.last("describe_rule") == {
        "Name": "r",
        "EventBusName": "galaxy-events",
    }

    adapter.delete_rule(name="r", event_bus_name="galaxy-events")
    assert client.last("delete_rule") == {
        "Name": "r",
        "EventBusName": "galaxy-events",
    }

    adapter.put_targets(rule="r", event_bus_name="galaxy-events", targets=[{"Id": "d"}])
    assert client.last("put_targets") == {
        "Rule": "r",
        "EventBusName": "galaxy-events",
        "Targets": [{"Id": "d"}],
    }

    adapter.remove_targets(rule="r", event_bus_name="galaxy-events", ids=["probe"])
    assert client.last("remove_targets") == {
        "Rule": "r",
        "EventBusName": "galaxy-events",
        "Ids": ["probe"],
    }

    # m-0346: the delete path lists the rule's targets first (ListTargetsByRule).
    adapter.list_targets_by_rule(rule="r", event_bus_name="galaxy-events")
    assert client.last("list_targets_by_rule") == {
        "Rule": "r",
        "EventBusName": "galaxy-events",
    }

    adapter.list_rules(name_prefix="galaxy-eventhub-", event_bus_name="galaxy-events")
    assert client.last("list_rules") == {
        "NamePrefix": "galaxy-eventhub-",
        "EventBusName": "galaxy-events",
    }
    # The pagination token is only passed when present.
    adapter.list_rules(
        name_prefix="galaxy-eventhub-",
        event_bus_name="galaxy-events",
        next_token="tok",
    )
    assert client.last("list_rules")["NextToken"] == "tok"

    adapter.list_tags_for_resource(resource_arn="arn:aws:events:r:1:rule/bus/r")
    # DEF-6.2-4 (m-0443): the EventBridge parameter is ``ResourceARN`` (all
    # caps). The old assertion pinned the wrong ``ResourceArn``, which is why
    # the unit suite stayed green while real AWS raised ParamValidationError.
    assert client.last("list_tags_for_resource") == {
        "ResourceARN": "arn:aws:events:r:1:rule/bus/r"
    }


def test_list_tags_for_resource_passes_botocore_validation_under_moto() -> None:
    """DEF-6.2-4 regression: drive the adapter over a REAL boto3 client under
    moto, so botocore's own parameter validation — the check that raised
    ParamValidationError on real AWS — pins the ``ResourceARN`` spelling
    offline. A wrong-cased parameter fails here before any request."""
    import boto3

    with mock_aws():
        seed = boto3.client("events", region_name="us-east-2")
        seed.create_event_bus(Name="bus")
        seed.put_rule(Name="r", EventBusName="bus", EventPattern="{}")
        adapter = deps.Boto3EventBusClient(
            boto3.client("events", region_name="us-east-2")
        )
        result = adapter.list_tags_for_resource(
            resource_arn="arn:aws:events:us-east-2:123456789012:rule/bus/r"
        )
    assert result["Tags"] == []


def test_event_bus_client_put_events_translates_entries() -> None:
    client = RecordingClient()
    adapter = deps.Boto3EventBusClient(client)
    entries = [{"Source": "urn:galaxy:x", "DetailType": "t", "Detail": "{}"}]
    adapter.put_events(entries=entries)
    assert client.last("put_events") == {"Entries": entries}


def test_event_bus_client_create_rule_upserts_and_attaches_targets() -> None:
    """``create_rule`` maps onto put_rule + put_targets; EventBridge tags are
    a sorted {Key, Value} list (unlike SQS create_queue's plain dict)."""
    client = RecordingClient({"put_rule": {"RuleArn": "arn:r"}})
    adapter = deps.Boto3EventBusClient(client)
    result = adapter.create_rule(
        name="r",
        event_bus_name="galaxy-events",
        event_pattern="{}",
        targets=[{"Id": "probe", "Arn": "arn:q"}],
        tags={"owner": "event-hub", "project": "galaxy"},
    )
    assert result == {"RuleArn": "arn:r"}
    assert client.last("put_rule") == {
        "Name": "r",
        "EventBusName": "galaxy-events",
        "EventPattern": "{}",
        "Tags": [
            {"Key": "owner", "Value": "event-hub"},
            {"Key": "project", "Value": "galaxy"},
        ],
    }
    assert client.last("put_targets") == {
        "Rule": "r",
        "EventBusName": "galaxy-events",
        "Targets": [{"Id": "probe", "Arn": "arn:q"}],
    }


def test_event_bus_client_create_rule_without_tags_or_targets() -> None:
    client = RecordingClient()
    adapter = deps.Boto3EventBusClient(client)
    adapter.create_rule(
        name="r", event_bus_name="galaxy-events", event_pattern="{}", targets=[]
    )
    assert "Tags" not in client.last("put_rule")
    assert not [op for op, _ in client.calls if op == "put_targets"]


# ---------------------------------------------------------------------------
# Boto3SqsClient — the lowercase-`tags` split
# ---------------------------------------------------------------------------


def test_sqs_client_create_queue_uses_lowercase_tags() -> None:
    """SQS CreateQueue takes ``tags`` (lowercase); a capital ``Tags`` is a
    botocore ParamValidationError (→ 500)."""
    client = RecordingClient()
    adapter = deps.Boto3SqsClient(client)
    adapter.create_queue(
        queue_name="q",
        attributes={"MessageRetentionPeriod": "345600"},
        tags={"owner": "event-hub"},
    )
    assert client.last("create_queue") == {
        "QueueName": "q",
        "Attributes": {"MessageRetentionPeriod": "345600"},
        "tags": {"owner": "event-hub"},
    }


def test_sqs_client_create_queue_minimal() -> None:
    client = RecordingClient()
    deps.Boto3SqsClient(client).create_queue(queue_name="q")
    assert client.last("create_queue") == {"QueueName": "q"}


def test_sqs_client_translates_the_message_surface() -> None:
    client = RecordingClient()
    adapter = deps.Boto3SqsClient(client)
    adapter.get_queue_url(queue_name="q")
    assert client.last("get_queue_url") == {"QueueName": "q"}
    adapter.get_queue_attributes(queue_url="u", attribute_names=["Policy"])
    assert client.last("get_queue_attributes") == {
        "QueueUrl": "u",
        "AttributeNames": ["Policy"],
    }
    adapter.set_queue_attributes(queue_url="u", attributes={"Policy": "{}"})
    assert client.last("set_queue_attributes") == {
        "QueueUrl": "u",
        "Attributes": {"Policy": "{}"},
    }
    adapter.delete_queue(queue_url="u")
    assert client.last("delete_queue") == {"QueueUrl": "u"}
    adapter.list_queue_tags(queue_url="u")
    assert client.last("list_queue_tags") == {"QueueUrl": "u"}
    adapter.receive_message(
        queue_url="u",
        max_number_of_messages=10,
        wait_time_seconds=5,
        visibility_timeout=5,
    )
    assert client.last("receive_message") == {
        "QueueUrl": "u",
        "MaxNumberOfMessages": 10,
        "WaitTimeSeconds": 5,
        "VisibilityTimeout": 5,
    }
    adapter.send_message(queue_url="u", message_body="b")
    assert client.last("send_message") == {"QueueUrl": "u", "MessageBody": "b"}
    adapter.send_message(
        queue_url="u",
        message_body="b",
        message_attributes={"a": {"DataType": "String"}},
    )
    assert client.last("send_message")["MessageAttributes"] == {
        "a": {"DataType": "String"}
    }
    adapter.delete_message(queue_url="u", receipt_handle="rh")
    assert client.last("delete_message") == {"QueueUrl": "u", "ReceiptHandle": "rh"}


# ---------------------------------------------------------------------------
# Boto3DdbClient — the raw-value surface over the boto3 resource
# ---------------------------------------------------------------------------


class RecordingTable:
    def __init__(self, log: list[tuple[str, dict[str, Any]]]) -> None:
        self._log = log

    def __getattr__(self, name: str) -> Any:
        def call(**kwargs: Any) -> Any:
            self._log.append((name, kwargs))
            return {}

        return call


class RecordingResource:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def Table(self, name: str) -> RecordingTable:
        return RecordingTable(self.calls)


def test_ddb_client_exposes_the_raw_value_surface() -> None:
    resource = RecordingResource()
    adapter = deps.Boto3DdbClient(resource)
    adapter.put_item(TableName="t", Item={"id": "x"})
    assert resource.calls[-1] == ("put_item", {"Item": {"id": "x"}})
    adapter.put_item(
        TableName="t", Item={"id": "x"}, ConditionExpression="attribute_not_exists(id)"
    )
    assert resource.calls[-1] == (
        "put_item",
        {"Item": {"id": "x"}, "ConditionExpression": "attribute_not_exists(id)"},
    )
    adapter.get_item(TableName="t", Key={"id": "x"})
    assert resource.calls[-1] == ("get_item", {"Key": {"id": "x"}})
    adapter.delete_item(TableName="t", Key={"id": "x"})
    assert resource.calls[-1] == ("delete_item", {"Key": {"id": "x"}})


# ---------------------------------------------------------------------------
# The lazy production seams (offline: client construction makes no call)
# ---------------------------------------------------------------------------


def test_lazy_getters_build_the_boto3_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    events = deps.get_events()
    assert isinstance(events, deps.Boto3EventBusClient)
    assert deps.get_events() is events  # cached
    sqs = deps.get_sqs()
    assert isinstance(sqs, deps.Boto3SqsClient)
    assert deps.get_sqs() is sqs
    secrets = deps.get_secrets()
    assert secrets is not None
    assert deps.get_secrets() is secrets
    ddb = deps.get_ddb()
    assert isinstance(ddb, deps.Boto3DdbClient)
    assert deps.get_ddb() is ddb


def test_account_id_prefers_the_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deps.set_account_id(None)  # clear the suite fixture's cached value
    monkeypatch.setenv("GALAXY_AWS_ACCOUNT_ID", "000000000000")
    assert deps.get_account_id() == "000000000000"


def test_account_id_falls_back_to_sts_under_moto() -> None:
    """Without the override the account id comes from STS (lazy, cached)."""
    deps.set_account_id(None)
    with mock_aws():
        # moto's STS answers get_caller_identity with its fixed account id.
        assert deps.get_account_id() == "123456789012"
        assert deps.get_account_id() == "123456789012"  # cached


def test_token_provider_defaults_to_the_m2m_fetcher() -> None:
    provider = deps.get_token_provider()
    assert callable(provider)
    # An injected provider wins (the provider itself is returned, not called).
    deps.set_token_provider(lambda: "tok")
    assert deps.get_token_provider()() == "tok"


def test_setters_replace_the_seams() -> None:
    sentinel = RecordingClient()
    deps.set_events(deps.Boto3EventBusClient(sentinel))
    assert cast(Any, deps.get_events())._client is sentinel
    deps.set_sqs(deps.Boto3SqsClient(sentinel))
    assert cast(Any, deps.get_sqs())._client is sentinel
    deps.set_account_id("123456789012")
    assert deps.get_account_id() == "123456789012"
    deps.set_secrets("secret-sentinel")
    assert deps.get_secrets() == "secret-sentinel"
    deps.set_ddb("ddb-sentinel")
    assert deps.get_ddb() == "ddb-sentinel"
    vp_sentinel: Any = object()
    deps.set_vp_client(vp_sentinel)
    assert deps.get_vp_client() is vp_sentinel
    provider_sentinel: Any = object()
    deps.set_provider(provider_sentinel)
    assert deps.get_provider() is provider_sentinel


def test_config_reads_the_activation_env_with_the_int_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The delivered int-guard style: an unparseable value falls back to the
    default (20) — never a crash. (A negative value parses and is used as-is:
    an operational misconfiguration, not a code path the hub guards.)"""
    monkeypatch.setenv("GALAXY_EVENTHUB_ACTIVATION_BUDGET_S", "30")
    assert config.activation_budget_s() == 30
    monkeypatch.setenv("GALAXY_EVENTHUB_ACTIVATION_BUDGET_S", "not-a-number")
    assert config.activation_budget_s() == config.DEFAULT_ACTIVATION_BUDGET_S
    monkeypatch.delenv("GALAXY_EVENTHUB_ACTIVATION_BUDGET_S")
    assert config.activation_budget_s() == config.DEFAULT_ACTIVATION_BUDGET_S
    assert config.probe_queue_name()  # the delivered default name
