"""Injectable dependency seams (design › Handlers — thin parse → domain → map).

Every external edge the hub touches — DSQL, Verified Permissions, EventBridge,
SQS, the AWS account id — is reached through a module-level seam that unit
tests replace with a fake, so the whole component tests with no AWS. In
production the seams are ``None`` and the real clients are built lazily on
first use (``None`` for the DSQL provider makes
:func:`galaxy_common.db.transaction` fall back to the ``GALAXY_DSQL_*``
environment configuration).

The client protocols use the snake_case shape; the boto3 adapters below
translate to the camelCase wire shape (the same pattern as
``galaxy_common.policy._Boto3PolicyClient``).
"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

from galaxy_common.db import ConnectionProvider
from galaxy_common.policy import PolicyClient

from event_hub import config

__all__ = [
    "EventBusClient",
    "SqsClient",
    "get_account_id",
    "get_ddb",
    "get_events",
    "get_provider",
    "get_secrets",
    "get_token_provider",
    "get_vp_client",
    "reset",
    "set_account_id",
    "set_ddb",
    "set_events",
    "set_provider",
    "set_secrets",
    "set_sqs",
    "set_token_provider",
    "set_vp_client",
]


@runtime_checkable
class EventBusClient(Protocol):
    """The EventBridge surface the hub uses (injectable for tests)."""

    def put_events(self, *, entries: list[dict[str, Any]]) -> dict[str, Any]: ...

    def create_rule(
        self,
        *,
        name: str,
        event_bus_name: str,
        event_pattern: str,
        targets: list[dict[str, Any]],
        tags: dict[str, str] | None = None,
    ) -> dict[str, Any]: ...

    def describe_rule(self, *, name: str, event_bus_name: str) -> dict[str, Any]: ...

    def delete_rule(self, *, name: str, event_bus_name: str) -> dict[str, Any]: ...

    def put_targets(
        self, *, rule: str, event_bus_name: str, targets: list[dict[str, Any]]
    ) -> dict[str, Any]: ...

    def remove_targets(
        self, *, rule: str, event_bus_name: str, ids: list[str]
    ) -> dict[str, Any]: ...

    def list_targets_by_rule(
        self, *, rule: str, event_bus_name: str
    ) -> dict[str, Any]: ...

    def list_rules(
        self,
        *,
        name_prefix: str,
        event_bus_name: str,
        next_token: str | None = None,
    ) -> dict[str, Any]: ...

    def list_tags_for_resource(self, *, resource_arn: str) -> dict[str, Any]: ...


@runtime_checkable
class SqsClient(Protocol):
    """The SQS surface the hub uses (injectable for tests)."""

    def create_queue(
        self,
        *,
        queue_name: str,
        attributes: dict[str, str] | None = None,
        tags: dict[str, str] | None = None,
    ) -> dict[str, Any]: ...

    def get_queue_url(self, *, queue_name: str) -> dict[str, Any]: ...

    def get_queue_attributes(
        self, *, queue_url: str, attribute_names: list[str]
    ) -> dict[str, Any]: ...

    def set_queue_attributes(
        self, *, queue_url: str, attributes: dict[str, str]
    ) -> dict[str, Any]: ...

    def delete_queue(self, *, queue_url: str) -> dict[str, Any]: ...

    def list_queue_tags(self, *, queue_url: str) -> dict[str, Any]: ...

    def receive_message(
        self,
        *,
        queue_url: str,
        max_number_of_messages: int = 10,
        wait_time_seconds: int = 1,
        visibility_timeout: int = 30,
    ) -> dict[str, Any]: ...

    def send_message(
        self,
        *,
        queue_url: str,
        message_body: str,
        message_attributes: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    def delete_message(
        self, *, queue_url: str, receipt_handle: str
    ) -> dict[str, Any]: ...


def _as_dict(result: Any) -> dict[str, Any]:
    """Normalize a boto3 response (Any) to the protocol's dict shape."""
    return dict(result)


class Boto3EventBusClient:
    """Adapter: the :class:`EventBusClient` protocol over boto3 ``events``."""

    def __init__(self, boto_client: Any) -> None:
        self._client = boto_client

    def put_events(self, *, entries: list[dict[str, Any]]) -> dict[str, Any]:
        return _as_dict(self._client.put_events(Entries=entries))

    def create_rule(
        self,
        *,
        name: str,
        event_bus_name: str,
        event_pattern: str,
        targets: list[dict[str, Any]],
        tags: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        # EventBridge has no `create_rule`: `put_rule` upserts the rule
        # (Name/EventBusName/EventPattern/Tags) and `put_targets` attaches the
        # delivery target. Only this adapter touches the real boto3 client —
        # the test fake implements the protocol's `create_rule` directly, so
        # this mapping is exercised only against real AWS (deploy smoke).
        rule_kwargs: dict[str, Any] = {
            "Name": name,
            "EventBusName": event_bus_name,
            "EventPattern": event_pattern,
        }
        if tags:
            # EventBridge put_rule takes Tags as a list of {Key, Value} maps
            # (SQS create_queue takes a plain dict — the two APIs differ).
            rule_kwargs["Tags"] = [
                {"Key": k, "Value": v} for k, v in sorted(tags.items())
            ]
        result = _as_dict(self._client.put_rule(**rule_kwargs))
        if targets:
            _as_dict(
                self._client.put_targets(
                    Rule=name,
                    EventBusName=event_bus_name,
                    Targets=targets,
                )
            )
        return result

    def describe_rule(self, *, name: str, event_bus_name: str) -> dict[str, Any]:
        # test-eh-3: the rules live on the CUSTOM bus — without EventBusName
        # EventBridge searches the DEFAULT bus and raises
        # ResourceNotFoundException (every unregister 500'd).
        return _as_dict(
            self._client.describe_rule(Name=name, EventBusName=event_bus_name)
        )

    def delete_rule(self, *, name: str, event_bus_name: str) -> dict[str, Any]:
        # test-eh-3 lesson: the rules live on the CUSTOM bus — EventBusName
        # is passed so EventBridge does not search the default bus.
        return _as_dict(
            self._client.delete_rule(Name=name, EventBusName=event_bus_name)
        )

    def put_targets(
        self, *, rule: str, event_bus_name: str, targets: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return _as_dict(
            self._client.put_targets(
                Rule=rule, EventBusName=event_bus_name, Targets=targets
            )
        )

    def remove_targets(
        self, *, rule: str, event_bus_name: str, ids: list[str]
    ) -> dict[str, Any]:
        return _as_dict(
            self._client.remove_targets(Rule=rule, EventBusName=event_bus_name, Ids=ids)
        )

    def list_targets_by_rule(self, *, rule: str, event_bus_name: str) -> dict[str, Any]:
        # m-0346: DeleteRule is rejected while ANY target remains, so the
        # delete path lists the rule's targets first (ListTargetsByRule).
        return _as_dict(
            self._client.list_targets_by_rule(Rule=rule, EventBusName=event_bus_name)
        )

    def list_rules(
        self,
        *,
        name_prefix: str,
        event_bus_name: str,
        next_token: str | None = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "NamePrefix": name_prefix,
            "EventBusName": event_bus_name,
        }
        if next_token is not None:
            kwargs["NextToken"] = next_token
        return _as_dict(self._client.list_rules(**kwargs))

    def list_tags_for_resource(self, *, resource_arn: str) -> dict[str, Any]:
        # DEF-6.2-4 (m-0443): the EventBridge API parameter is ``ResourceARN``
        # (all caps, REQUIRED). ``ResourceArn`` raises a botocore
        # ParamValidationError before any request — which broke the D3
        # orphan-rule reconciliation on real AWS while the unit suite (a
        # hand-written stub) stayed green.
        return _as_dict(self._client.list_tags_for_resource(ResourceARN=resource_arn))


class Boto3SqsClient:
    """Adapter: the :class:`SqsClient` protocol over boto3 ``sqs``."""

    def __init__(self, boto_client: Any) -> None:
        self._client = boto_client

    def create_queue(
        self,
        *,
        queue_name: str,
        attributes: dict[str, str] | None = None,
        tags: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {"QueueName": queue_name}
        if attributes:
            kwargs["Attributes"] = attributes
        if tags:
            # SQS CreateQueue takes `tags` (lowercase) — unlike EventBridge's
            # CreateRule which takes `Tags`. A capital `Tags` is rejected by
            # botocore parameter validation (ParamValidationError → 500).
            kwargs["tags"] = tags
        return _as_dict(self._client.create_queue(**kwargs))

    def get_queue_url(self, *, queue_name: str) -> dict[str, Any]:
        return _as_dict(self._client.get_queue_url(QueueName=queue_name))

    def get_queue_attributes(
        self, *, queue_url: str, attribute_names: list[str]
    ) -> dict[str, Any]:
        return _as_dict(
            self._client.get_queue_attributes(
                QueueUrl=queue_url, AttributeNames=attribute_names
            )
        )

    def set_queue_attributes(
        self, *, queue_url: str, attributes: dict[str, str]
    ) -> dict[str, Any]:
        return _as_dict(
            self._client.set_queue_attributes(QueueUrl=queue_url, Attributes=attributes)
        )

    def delete_queue(self, *, queue_url: str) -> dict[str, Any]:
        return _as_dict(self._client.delete_queue(QueueUrl=queue_url))

    def list_queue_tags(self, *, queue_url: str) -> dict[str, Any]:
        return _as_dict(self._client.list_queue_tags(QueueUrl=queue_url))

    def receive_message(
        self,
        *,
        queue_url: str,
        max_number_of_messages: int = 10,
        wait_time_seconds: int = 1,
        visibility_timeout: int = 30,
    ) -> dict[str, Any]:
        return _as_dict(
            self._client.receive_message(
                QueueUrl=queue_url,
                MaxNumberOfMessages=max_number_of_messages,
                WaitTimeSeconds=wait_time_seconds,
                VisibilityTimeout=visibility_timeout,
            )
        )

    def send_message(
        self,
        *,
        queue_url: str,
        message_body: str,
        message_attributes: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {"QueueUrl": queue_url, "MessageBody": message_body}
        if message_attributes:
            kwargs["MessageAttributes"] = message_attributes
        return _as_dict(self._client.send_message(**kwargs))

    def delete_message(self, *, queue_url: str, receipt_handle: str) -> dict[str, Any]:
        return _as_dict(
            self._client.delete_message(
                QueueUrl=queue_url, ReceiptHandle=receipt_handle
            )
        )


class Boto3DdbClient:
    """Adapter: the raw-value DynamoDB surface the demo consumer uses, over a
    boto3 DynamoDB *resource*.

    The boto3 *client*'s put_item/get_item/delete_item require hand-built
    AttributeValue dicts (``{"S": ...}`` / ``{"N": ...}``); the *resource*'s
    Table methods accept and return plain Python values (serializing internally).
    This exposes that raw-value, client-style surface (``put_item(TableName=...)``)
    on the resource, so production matches the test fake (``FakeDdb``) and the
    consumer code without building AttributeValue dicts by hand.
    """

    def __init__(self, boto_resource: Any) -> None:
        self._resource = boto_resource

    def put_item(
        self,
        *,
        TableName: str,
        Item: dict[str, Any],
        ConditionExpression: str | None = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {"Item": Item}
        if ConditionExpression is not None:
            kwargs["ConditionExpression"] = ConditionExpression
        return _as_dict(self._resource.Table(TableName).put_item(**kwargs))

    def get_item(self, *, TableName: str, Key: dict[str, Any]) -> dict[str, Any]:
        return _as_dict(self._resource.Table(TableName).get_item(Key=Key))

    def delete_item(self, *, TableName: str, Key: dict[str, Any]) -> dict[str, Any]:
        return _as_dict(self._resource.Table(TableName).delete_item(Key=Key))


_provider: ConnectionProvider | None = None
_vp_client: PolicyClient | None = None
_events_client: EventBusClient | None = None
_sqs_client: SqsClient | None = None
_account_id: str | None = None
_boto_events: Any | None = None
_boto_sqs: Any | None = None
_secrets_client: Any | None = None
_ddb_client: Any | None = None
_token_provider: Callable[[], str] | None = None


def get_provider() -> ConnectionProvider | None:
    """The DSQL connection provider (None → the ``GALAXY_DSQL_*`` default)."""
    return _provider


def set_provider(provider: ConnectionProvider | None) -> None:
    global _provider
    _provider = provider


def get_vp_client() -> PolicyClient | None:
    """The policy decision client (None → the lazy boto3 VP client)."""
    return _vp_client


def set_vp_client(client: PolicyClient | None) -> None:
    global _vp_client
    _vp_client = client


def get_events() -> EventBusClient:
    """The EventBridge client (lazy boto3 in production)."""
    global _events_client, _boto_events
    if _events_client is None:
        if _boto_events is None:
            import boto3

            _boto_events = boto3.client("events", region_name=config.aws_region())
        _events_client = Boto3EventBusClient(_boto_events)
    return _events_client


def set_events(client: EventBusClient | None) -> None:
    global _events_client
    _events_client = client


def get_sqs() -> SqsClient:
    """The SQS client (lazy boto3 in production)."""
    global _sqs_client, _boto_sqs
    if _sqs_client is None:
        if _boto_sqs is None:
            import boto3

            _boto_sqs = boto3.client("sqs", region_name=config.aws_region())
        _sqs_client = Boto3SqsClient(_boto_sqs)
    return _sqs_client


def set_sqs(client: SqsClient | None) -> None:
    global _sqs_client
    _sqs_client = client


def get_account_id() -> str:
    """The AWS account id (queue ARNs); lazy STS in production, cached."""
    global _account_id
    if _account_id is None:
        override = os.environ.get("GALAXY_AWS_ACCOUNT_ID")
        if override:
            _account_id = override
        else:
            import boto3

            _account_id = boto3.client("sts").get_caller_identity()["Account"]
    return str(_account_id)


def set_account_id(account_id: str | None) -> None:
    global _account_id
    _account_id = account_id


def get_secrets() -> Any:
    """The Secrets Manager client (lazy boto3 in production; demo publisher)."""
    global _secrets_client
    if _secrets_client is None:
        import boto3

        _secrets_client = boto3.client(
            "secretsmanager", region_name=config.aws_region()
        )
    return _secrets_client


def set_secrets(client: Any | None) -> None:
    global _secrets_client
    _secrets_client = client


def get_ddb() -> Any:
    """The DynamoDB client (lazy boto3 resource in production; demo consumer)."""
    global _ddb_client
    if _ddb_client is None:
        import boto3

        _ddb_client = Boto3DdbClient(
            boto3.resource("dynamodb", region_name=config.aws_region())
        )
    return _ddb_client


def set_ddb(client: Any | None) -> None:
    global _ddb_client
    _ddb_client = client


def get_token_provider() -> Callable[[], str]:
    """The M2M bearer-token provider (the demo publisher's HubPublisher).

    Defaults to the Secrets-Manager-backed client-credentials fetch in
    :mod:`event_hub.demo.m2m`; tests inject a fake.
    """
    if _token_provider is not None:
        return _token_provider
    from event_hub.demo import m2m

    return m2m.m2m_token_provider()


def set_token_provider(provider: Callable[[], str] | None) -> None:
    global _token_provider
    _token_provider = provider


def reset() -> None:
    """Restore the production seams (test teardown)."""
    global _provider, _vp_client, _events_client, _sqs_client
    global _account_id, _boto_events, _boto_sqs
    global _secrets_client, _ddb_client, _token_provider
    _provider = None
    _vp_client = None
    _events_client = None
    _sqs_client = None
    _account_id = None
    _boto_events = None
    _boto_sqs = None
    _secrets_client = None
    _ddb_client = None
    _token_provider = None
