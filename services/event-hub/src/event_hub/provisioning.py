"""Delivery-pipeline provisioning and retirement (ADR-0002, design › Q4).

Each registration provisions its own delivery pipeline:

- ``CreateQueue`` ``galaxy-eventhub-<consumerId>`` (4-day retention) and
  ``galaxy-eventhub-<consumerId>-dlq`` (14-day retention) — **ensure
  idempotent**: ``CreateQueue`` on an existing queue returns its URL (a
  consumer stack may pre-provision its own queue + DLQ + ESM; the demo
  consumer does);
- redrive policy ``{"maxReceiveCount": "5", "deadLetterTargetArn": <dlqArn>}``
  on the source queue — set **only on hub-owned queues**; a pre-provisioned
  queue is **verified** to carry the policy (missing → ``400 InvalidCallback``
  reason ``ConsumerQueueMissingDeadLetter``);
- ``CreateRule`` ``galaxy-eventhub-rule-<subscriptionId>`` on the bus with
  the pattern derived from the registration query — built as a **JSON
  structure from validated values, never string-concatenated** (T-6);
- every hub-created resource tagged ``owner=event-hub`` (plus the §7 tags).

**Ownership** is decided by the ``owner=event-hub`` tag: the hub deletes
queues on unregister **only if it created them**; pre-provisioned queues are
left to their owning stack (no drift, no destructive surprise — T-17).

**Retirement ordering** (design › Unregister): ``DisableRule`` first (stops
delivery immediately — the spec-critical step), then the row is retired, then
hub-owned queues are deleted best-effort. Every failure mode converges on
retry: a failure before the retire leaves the row ``active`` (retry re-runs;
``DisableRule`` is idempotent); retiring first would strand a
disabled-rule-but-active-row state that retry could never clean (retry would
404).
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any
from urllib.parse import parse_qsl

from botocore.exceptions import ClientError
from galaxy_common import TmfApiError, TmfErrorKind

from event_hub import config, deps

__all__ = [
    "MAX_QUERY_LENGTH",
    "MAX_QUERY_VALUE_LENGTH",
    "QUERY_KEYS",
    "base_tags",
    "delete_hub_queues",
    "derive_rule_pattern",
    "disable_delivery_rule",
    "ensure_rule",
    "provision_subscription",
    "queue_arn",
    "rule_name_for",
    "validate_callback",
    "validate_query",
]

_logger = logging.getLogger(__name__)

#: Query grammar bounds (design › Query grammar; TM-05).
QUERY_KEYS: tuple[str, ...] = ("component", "eventType", "subject", "orderid", "source")
MAX_QUERY_VALUE_LENGTH = 256
MAX_QUERY_LENGTH = 2048

#: Delivery queue retention: 4 days (345600 s); DLQ: 14 days (1209600 s —
#: longer than the source queue, per the SQS DLQ retention guidance).
DELIVERY_RETENTION_S = 345600
DLQ_RETENTION_S = 1209600

#: The redrive policy's receive budget (exactly 5 — the spec requirement).
MAX_RECEIVE_COUNT = "5"

#: The ownership tag (design › Provisioning and retirement).
OWNER_TAG_KEY = "owner"
OWNER_TAG_VALUE = "event-hub"

#: boto3 error codes meaning "the rule already exists" (the EventBridge
#: service model declares no modeled errors; these are the runtime codes).
_RULE_EXISTS_CODES = frozenset({"RuleAlreadyExists", "ConflictException"})

#: Consumer id grammar (contract: ``^[a-z][a-z0-9-]{1,39}$``) — regex-pinned
#: before the queue-name interpolation (T-6).
_CALLBACK_RE = re.compile(r"^sqs:([a-z][a-z0-9-]{1,39})$")


def base_tags() -> dict[str, str]:
    """The §7 tags + the ownership tag for hub-created resources."""
    return {
        "project": "galaxy",
        "env": config.deployment_env(),
        "component": "event-hub",
        OWNER_TAG_KEY: OWNER_TAG_VALUE,
    }


def queue_arn(queue_name: str) -> str:
    """The SQS queue ARN (region + account from the deployed environment)."""
    return f"arn:aws:sqs:{config.aws_region()}:{deps.get_account_id()}:{queue_name}"


def rule_name_for(consumer_id: str) -> str:
    """The deterministic per-consumer bus rule name (rc-2).

    ``galaxy-eventhub-<consumerId>`` — one active registration per consumer
    (enforced by the DB guard, migration 0008) makes it unique. A retry
    therefore converges via the existing describe-and-verify path
    (``RuleAlreadyExists`` → same derived pattern → success), and a stranded
    row (persist window failed) is recoverable: unregister re-derives the
    same name from ``consumer_id`` and disables the existing rule even when
    the row's ``rule_name`` column is NULL.
    """
    return f"{config.queue_prefix()}-{consumer_id}"


def validate_callback(callback: str) -> str:
    """Validate the callback grammar; return the ``consumerId``.

    ``sqs:<consumerId>`` with ``consumerId`` matching
    ``^[a-z][a-z0-9-]{1,39}$``. ``https:`` callbacks are rejected with
    ``400 InvalidCallback`` (HTTP callback delivery is a later change behind
    the integration hub's SSRF guard — this change has no SSRF surface).
    """
    match = _CALLBACK_RE.match(callback or "")
    if match is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidCallback",
            message="callback must be sqs:<consumerId> in this release",
        )
    return match.group(1)


def validate_query(query: str) -> dict[str, str]:
    """Validate the query grammar; return the parsed query dict.

    ``&``-separated ``key=value`` pairs (values URL-encoded), keys restricted
    to :data:`QUERY_KEYS`, each with a single exact-match value. Empty/absent
    query matches every event. Unknown key, empty value, malformed syntax, a
    value over 256 characters or a whole query over 2048 → ``400
    InvalidQuery`` (TM-05).
    """
    if len(query) > MAX_QUERY_LENGTH:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidQuery",
            message=f"query exceeds maximum length ({MAX_QUERY_LENGTH})",
        )
    if not query:
        return {}
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True)
    except ValueError as exc:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidQuery",
            message="malformed query syntax",
        ) from exc
    parsed: dict[str, str] = {}
    for key, value in pairs:
        if key not in QUERY_KEYS:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidQuery",
                message=f"unknown query key: {key}",
            )
        if key in parsed:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidQuery",
                message=f"duplicate query key: {key}",
            )
        if not value:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidQuery",
                message=f"empty value for query key: {key}",
            )
        if len(value) > MAX_QUERY_VALUE_LENGTH:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidQuery",
                message=f"query value exceeds maximum length ({MAX_QUERY_VALUE_LENGTH}): {key}",
            )
        parsed[key] = value
    return parsed


def derive_rule_pattern(parsed_query: dict[str, str]) -> dict[str, Any]:
    """Derive the EventBridge rule event pattern from a validated query.

    Fragments (design › Query → EventBridge rule pattern), AND-ed into one
    pattern:

    | Query key    | Rule pattern fragment                     |
    |--------------|-------------------------------------------|
    | ``component`` | ``"source": [{"prefix": "urn:galaxy:X"}]`` |
    | ``source``    | ``"source": ["S"]`` (exact)                |
    | ``eventType`` | ``"detail-type": [{"suffix": ".X"}]``      |
    | ``subject``   | ``"resources": ["S"]``                     |
    | ``orderid``   | ``"detail": {"orderid": ["O"]}``           |

    An empty query yields ``{"source": [{"prefix": "urn:galaxy:"}]}``
    (match all). The pattern is built as a **JSON structure from validated
    values** — never string-concatenated — so a value cannot inject into the
    rule pattern (T-6). Keys are processed in a fixed order (``component``
    first, exact ``source`` last): when both are present the exact match
    wins deterministically regardless of the caller's pair order.
    """
    pattern: dict[str, Any] = {}
    for key in QUERY_KEYS:  # fixed order → deterministic merge on collision
        value = parsed_query.get(key)
        if value is None:
            continue
        if key == "component":
            pattern["source"] = [{"prefix": f"urn:galaxy:{value}"}]
        elif key == "source":
            pattern["source"] = [value]
        elif key == "eventType":
            pattern["detail-type"] = [{"suffix": f".{value}"}]
        elif key == "subject":
            pattern["resources"] = [value]
        elif key == "orderid":
            pattern["detail"] = {"orderid": [value]}
    if not pattern:
        return {"source": [{"prefix": "urn:galaxy:"}]}
    return pattern


def _is_hub_owned(sqs: Any, queue_url: str) -> bool:
    """Ownership by the ``owner=event-hub`` tag (design › queue ownership)."""
    try:
        response = sqs.list_queue_tags(queue_url=queue_url)
    except ClientError:
        return False
    tags = response.get("Tags") or {}
    return tags.get(OWNER_TAG_KEY) == OWNER_TAG_VALUE


def _ensure_queue(sqs: Any, queue_name: str, retention_s: int) -> str:
    """Ensure-idempotent ``CreateQueue``; return the queue URL.

    A pre-provisioned queue (the consumer's owning stack may have created it
    for an ESM) can carry a different attribute set than the hub would
    request — in which case ``CreateQueue`` raises ``QueueNameExists`` rather
    than returning the existing URL. Resolve it with ``GetQueueUrl`` and
    accept the queue as-is: it keeps its owning stack's attributes and tags,
    so it is **not** hub-owned (the caller's ownership check then routes it
    down the verify-don't-mutate path).
    """
    try:
        response = sqs.create_queue(
            queue_name=queue_name,
            attributes={"MessageRetentionPeriod": str(retention_s)},
            tags=base_tags(),
        )
        return str(response["QueueUrl"])
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code in ("QueueAlreadyExists", "QueueNameExists"):
            # The queue already exists — pre-provisioned by the consumer's
            # owning stack with a different attribute/tag set (SQS reports
            # QueueAlreadyExists for a tag/attribute mismatch). Accept it
            # as-is and resolve its URL; the caller's ownership check then
            # routes it down the verify-don't-mutate path.
            return str(sqs.get_queue_url(queue_name=queue_name)["QueueUrl"])
        raise


def _verify_preprovisioned_dead_letter(sqs: Any, queue_url: str) -> None:
    """A pre-provisioned queue must carry the dead-letter policy (T-17).

    Missing redrive policy (or ``maxReceiveCount`` != 5) → ``400
    InvalidCallback`` reason ``ConsumerQueueMissingDeadLetter``.
    """
    response = sqs.get_queue_attributes(
        queue_url=queue_url, attribute_names=["RedrivePolicy"]
    )
    raw = (response.get("Attributes") or {}).get("RedrivePolicy")
    policy: dict[str, Any] = {}
    if raw:
        try:
            loaded = json.loads(str(raw))
            if isinstance(loaded, dict):
                policy = loaded
        except json.JSONDecodeError:
            policy = {}
    if str(policy.get("maxReceiveCount", "")) != MAX_RECEIVE_COUNT:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="ConsumerQueueMissingDeadLetter",
            message="ConsumerQueueMissingDeadLetter",
        )


def ensure_rule(
    events: Any,
    *,
    name: str,
    bus_name: str,
    pattern: dict[str, Any],
    target_arn: str,
    role_arn: str | None = None,
) -> None:
    """Ensure-idempotent ``CreateRule`` with the derived pattern.

    ``RuleAlreadyExists`` → describe-and-verify → treat as success when the
    existing pattern matches the derived one (retry convergence); a
    conflicting pattern is an error (the caller compensates).
    """
    target: dict[str, Any] = {"Id": "delivery", "Arn": target_arn}
    if role_arn is None:
        role_arn = os.environ.get("GALAXY_EVENT_RULE_ROLE_ARN") or None
    if role_arn:
        target["RoleArn"] = role_arn
    try:
        events.create_rule(
            name=name,
            event_bus_name=bus_name,
            event_pattern=json.dumps(pattern, sort_keys=True),
            targets=[target],
            tags=base_tags(),
        )
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code not in _RULE_EXISTS_CODES:
            raise
        # test-eh-3: describe on the CUSTOM bus (the default-bus search would
        # raise ResourceNotFoundException and break the retry convergence).
        described = events.describe_rule(name=name, event_bus_name=bus_name)
        existing_raw = described.get("EventPattern") or "{}"
        try:
            existing = json.loads(str(existing_raw))
        except json.JSONDecodeError:
            existing = None
        if existing != pattern:
            raise RuntimeError(
                f"rule {name} already exists with a different event pattern"
            ) from exc


def _delivery_policy(queue_arn_value: str, account_id: str) -> str:
    """The EventBridge delivery resource policy for a hub-owned queue.

    Mirrors the CDK demo-queue policy (infra/lib/event-hub-stack.ts): Allow
    Principal Service ``events.amazonaws.com``, Action ``sqs:SendMessage``,
    Resource = the delivery queue ARN, Condition ``aws:SourceAccount`` = the
    account and ``aws:SecureTransport`` = true. Without this grant the bus
    rule's target cannot SendMessage to the queue and the listener receives
    NOTHING (test-eh-2 — the blocker). Built as a JSON structure from
    validated values, never string-concatenated.
    """
    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "events.amazonaws.com"},
                "Action": "sqs:SendMessage",
                "Resource": queue_arn_value,
                "Condition": {
                    "StringEquals": {"aws:SourceAccount": account_id},
                    "Bool": {"aws:SecureTransport": "true"},
                },
            }
        ],
    }
    return json.dumps(policy)


def provision_subscription(
    *, subscription_id: str, consumer_id: str, parsed_query: dict[str, str]
) -> dict[str, Any]:
    """Provision the delivery pipeline; return the provisioning record.

    The record (``queue_name``, ``dlq_name``, ``rule_name``,
    ``queue_hub_owned``) is persisted on the subscription row by the caller.
    Raises on failure — the caller compensates (row → ``retired``) and the
    idempotency gateway does not consume the key, so a retry converges
    (``CreateQueue``/``CreateRule`` are idempotent).
    """
    sqs = deps.get_sqs()
    events = deps.get_events()

    queue_name = f"{config.queue_prefix()}-{consumer_id}"
    dlq_name = f"{queue_name}-dlq"

    queue_url = _ensure_queue(sqs, queue_name, DELIVERY_RETENTION_S)
    hub_owned = _is_hub_owned(sqs, queue_url)
    _ensure_queue(sqs, dlq_name, DLQ_RETENTION_S)
    dlq_arn = queue_arn(dlq_name)

    if hub_owned:
        # test-eh-2 (blocker): the bus rule's target needs an explicit
        # EventBridge delivery grant on the queue — without it the rule is
        # ENABLED with the right pattern+target but the queue stays EMPTY.
        # Set the resource policy (mirroring the CDK demo-queue policy)
        # alongside the redrive policy, in one SetQueueAttributes call.
        sqs.set_queue_attributes(
            queue_url=queue_url,
            attributes={
                "RedrivePolicy": json.dumps(
                    {
                        "maxReceiveCount": MAX_RECEIVE_COUNT,
                        "deadLetterTargetArn": dlq_arn,
                    }
                ),
                "Policy": _delivery_policy(
                    queue_arn(queue_name), deps.get_account_id()
                ),
            },
        )
    else:
        # Pre-provisioned by the consumer's owning stack: verify it carries
        # the dead-letter policy; never mutate a queue the hub does not own.
        _verify_preprovisioned_dead_letter(sqs, queue_url)

    rule_name = rule_name_for(consumer_id)
    pattern = derive_rule_pattern(parsed_query)
    ensure_rule(
        events,
        name=rule_name,
        bus_name=config.event_bus_name(),
        pattern=pattern,
        target_arn=queue_arn(queue_name),
    )

    return {
        "queue_name": queue_name,
        "dlq_name": dlq_name,
        "rule_name": rule_name,
        "queue_hub_owned": hub_owned,
    }


def disable_delivery_rule(*, rule_name: str) -> None:
    """``DisableRule`` — stops delivery immediately (idempotent).

    test-eh-3: the rule lives on the custom bus — ``EventBusName`` is passed
    so EventBridge does not search the default bus (which would raise
    ResourceNotFoundException and strand the unregister).
    """
    deps.get_events().disable_rule(
        name=rule_name, event_bus_name=config.event_bus_name()
    )


def delete_hub_queues(*, queue_name: str, dlq_name: str) -> None:
    """Delete the hub-owned delivery queue, then its DLQ.

    Best-effort at the caller (a failure is logged + metriced ``OrphanQueue``
    and never blocks the 204). A queue that no longer exists is treated as
    already gone (retry convergence).
    """
    sqs = deps.get_sqs()
    for name in (queue_name, dlq_name):
        try:
            response = sqs.get_queue_url(queue_name=name)
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in ("QueueDoesNotExist", "AWS.SimpleQueueService.NonExistentQueue"):
                continue
            raise
        sqs.delete_queue(queue_url=str(response["QueueUrl"]))
