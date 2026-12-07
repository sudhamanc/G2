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
- ``CreateRule`` ``galaxy-eventhub-<consumerId>`` on the bus with
  the pattern derived from the registration query — built as a **JSON
  structure from validated values, never string-concatenated** (T-6);
- every hub-created resource tagged ``owner=event-hub`` (plus the §7 tags).

**Ownership** is decided by the ``owner=event-hub`` tag: the hub deletes
queues on unregister **only if it created them**; pre-provisioned queues are
left to their owning stack (no drift, no destructive surprise — T-17).

**Retirement ordering** (design › Unregister, ADR-0011): ``DeleteRule``
first (stops delivery immediately — the spec-critical step; the rule is
REMOVED, not left disabled, so no orphaned rules accumulate and
re-registration with a different query converges), then the row is retired.
Hub-owned queues are **NOT** deleted synchronously (DEF-6.2-1): SQS enforces
a 60 s cooldown on a deleted queue's NAME, so a synchronous delete would
block an immediate re-registration. The queues are left in place for
re-registration to reuse and the **sweeper reclaims them** after a grace
period (> 60 s; ``sweeper._reclaim_retired_queues``). Every failure mode
converges on retry: a failure before the retire leaves the row ``active``
(retry re-runs; ``DeleteRule`` is idempotent — ``ResourceNotFoundException``
= success); retiring first would strand a rule-but-no-row state that retry
could never clean (retry would 404).

**Registration activation** (design › D1, ADR-0010): the rule is provisioned
targeting ONLY the shared probe queue; ``verify_activation`` then proves the
rule ``ENABLED`` (stage A) and observes a synthetic canary end to end on the
probe queue (stage B) inside one bounded window before ``swap_targets``
attaches the consumer queue. Any expiry raises a TMF-shaped 503
(``DeliveryActivationTimeout``) and the caller compensates.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qsl

from aws_lambda_powertools import Metrics
from botocore.exceptions import ClientError
from galaxy_common import TmfApiError, TmfErrorKind
from galaxy_common.db import _rows_of, transaction

from event_hub import config, deps

__all__ = [
    "MAX_QUERY_LENGTH",
    "MAX_QUERY_VALUE_LENGTH",
    "QUERY_KEYS",
    "SELECT_ACTIVE_BY_CONSUMER",
    "base_tags",
    "delete_delivery_rule",
    "delete_hub_queues",
    "derive_rule_pattern",
    "ensure_rule",
    "provision_subscription",
    "queue_arn",
    "reconcile_rules_once",
    "rule_name_for",
    "swap_targets",
    "synthesize_canary",
    "validate_callback",
    "validate_query",
    "verify_activation",
    "verify_delivery_policy",
]

_logger = logging.getLogger(__name__)
_metrics = Metrics()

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

#: The same grammar for a rule name's consumer suffix (reconciliation).
_CONSUMER_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,39}$")

#: Activation verification (design › Answers — bounded-window sizing). One
#: ``time.monotonic()`` deadline bounds the whole verification; stage A is
#: additionally capped at 5 s (0.5 s poll interval); stage B takes the
#: remainder. Expiry at any stage raises ``DeliveryActivationTimeout``.
_STAGE_A_BUDGET_S = 5.0
_ACTIVATION_POLL_INTERVAL_S = 0.5
_CANARY_WAIT_SECONDS = 5
_CANARY_VISIBILITY_TIMEOUT_S = 5
_CANARY_MAX_MESSAGES = 10
#: m-0353: EventBridge takes a few seconds to propagate a newly-ENABLED rule
#: for matching, so the canary is RE-PUBLISHED at this cadence until observed
#: (a single publish right after stage A can be delivered nowhere).
_CANARY_REPUT_S = 2.5

#: The reconciliation lookup: an ACTIVE row for the consumer keeps the rule
#: (consumer-scoped, not row-scoped — a registration retry inserts a NEW row
#: for the same consumer; the parameterized query reuses the delivered
#: ``idx_event_subscription_consumer`` index). Shared with the
#: one-active-per-consumer fast-path check in ``subscriptions`` (CR-5: one
#: definition, no drift).
SELECT_ACTIVE_BY_CONSUMER = (
    "SELECT id FROM event_subscription WHERE consumer_id = %s AND state = %s"
)


def _monotonic() -> float:
    """The deadline clock (test seam — monkeypatched to simulate expiry)."""
    return time.monotonic()


def _sleep(seconds: float) -> None:
    """The poll sleep (test seam — never sleeps in unit tests)."""
    time.sleep(seconds)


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
    same name from ``consumer_id`` and DELETES the existing rule (ADR-0011 —
    removed, never left disabled) even when the row's ``rule_name`` column
    is NULL.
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

    ``QueueDeletedRecently`` (DEF-6.2-1): SQS enforces a 60 s cooldown on a
    queue NAME after it is deleted, so a re-registration landing inside the
    window cannot create the queue. The registration cannot wait it out (the
    activation budget is bounded), so the error is surfaced as a TMF-shaped
    **retryable 503** (``DOWNSTREAM_UNAVAILABLE``, reason
    ``QueueNameInCooldown``) instead of an unhandled 500 — the client retries
    after the cooldown and converges. The primary defense is that unregister
    no longer deletes the queues synchronously (the sweeper reclaims them
    after a grace period > 60 s), so an immediate re-registration reuses the
    still-present queue and never reaches this path.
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
        if code in (
            "QueueDeletedRecently",
            "AWS.SimpleQueueService.QueueDeletedRecently",
        ):
            # DEF-6.2-1: the queue name is in SQS's 60 s post-deletion
            # cooldown — retryable, a TMF-shaped 503, never an unhandled 500.
            # (Both the short code and the wire-prefixed form are handled,
            # the same way delete_hub_queues handles the queue-does-not-exist
            # pair.)
            raise TmfApiError(
                TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
                reason="QueueNameInCooldown",
                message=(
                    "the delivery queue name is in the SQS post-deletion "
                    "cooldown; retry after 60 seconds"
                ),
            ) from exc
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
    target_id: str,
    role_arn: str | None = None,
) -> None:
    """Ensure-idempotent ``CreateRule`` with the derived pattern.

    The rule is created targeting ONLY the given target (during registration
    the PROBE queue — the consumer target ``Id="delivery"`` is attached only
    by :func:`swap_targets` after activation is verified).

    ``RuleAlreadyExists`` → describe-and-verify → treat as success when the
    existing pattern matches the derived one (retry convergence); a
    conflicting pattern is an error (the caller compensates).
    """
    target: dict[str, Any] = {"Id": target_id, "Arn": target_arn}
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
    # The rule targets ONLY the shared probe queue during registration
    # (design › D1): the consumer target is attached by swap_targets after
    # the activation check — events published during the verification window
    # are pre-acknowledgment and go only to the probe queue.
    ensure_rule(
        events,
        name=rule_name,
        bus_name=config.event_bus_name(),
        pattern=pattern,
        target_arn=queue_arn(config.probe_queue_name()),
        target_id="probe",
    )

    return {
        "queue_name": queue_name,
        "dlq_name": dlq_name,
        "rule_name": rule_name,
        "queue_hub_owned": hub_owned,
    }


def _remove_rule_targets(events: Any, *, name: str, event_bus_name: str) -> None:
    """Remove every target of a rule before it is deleted (m-0346).

    EventBridge rejects ``DeleteRule`` while ANY target remains
    (``ValidationException: Rule can't be deleted since it has targets`` —
    found on real AWS during the deploy stage), so the delete path lists the
    rule's targets (``ListTargetsByRule``) and removes them
    (``RemoveTargets``) first. A rule that no longer exists is already gone
    (``ResourceNotFoundException`` = success — retry convergence).
    """
    try:
        response = events.list_targets_by_rule(rule=name, event_bus_name=event_bus_name)
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code == "ResourceNotFoundException":
            return  # the rule is already gone
        raise
    ids = [
        str(target["Id"])
        for target in response.get("Targets") or []
        if target.get("Id") is not None
    ]
    if ids:
        events.remove_targets(rule=name, event_bus_name=event_bus_name, ids=ids)


def delete_delivery_rule(*, rule_name: str) -> None:
    """``DeleteRule`` — removes the hub-owned rule (idempotent; ADR-0011).

    The rule is REMOVED, not left disabled: no orphaned rules accumulate and
    the deterministic per-consumer rule name is freed, so re-registration
    with a different query converges. EventBridge requires the rule's
    targets to be removed first (m-0346), so the sequence is
    ``ListTargetsByRule`` → ``RemoveTargets`` → ``DeleteRule``.
    ``ResourceNotFoundException`` at any step = the rule is already gone =
    success (retry convergence).

    test-eh-3: the rule lives on the custom bus — ``EventBusName`` is passed
    so EventBridge does not search the default bus (which would raise
    ResourceNotFoundException and strand the unregister).
    """
    events = deps.get_events()
    bus = config.event_bus_name()
    try:
        _remove_rule_targets(events, name=rule_name, event_bus_name=bus)
        events.delete_rule(name=rule_name, event_bus_name=bus)
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code == "ResourceNotFoundException":
            return  # already gone — success (retry convergence)
        raise


def synthesize_canary(
    *, subscription_id: str, parsed_query: dict[str, str]
) -> dict[str, Any]:
    """The activation canary as a PutEvents entry (design › Handlers › canary).

    Built as a **JSON structure from validated values only** (never
    string-concatenated — the delivered T-6 rule); the derivation mirrors
    :func:`derive_rule_pattern`'s precedence exactly (``source`` exact >
    ``component`` prefix > default), so the canary matches the rule's derived
    pattern field for field:

    | Query             | Canary field                          |
    |-------------------|---------------------------------------|
    | ``source=S``      | ``Source = S``                        |
    | ``component=X``   | ``Source = "urn:galaxy:X"``           |
    | neither           | ``Source = "urn:galaxy:eventhub-canary"`` |
    | ``eventType=X``   | ``DetailType = "galaxy.eventhub.canary.X"`` |
    | no ``eventType``  | ``DetailType = "galaxy.eventhub.canary.ProbeEvent"`` |
    | ``subject=S``     | ``Resources = ["S"]``                 |
    | no ``subject``    | ``Resources = ["canary:<subscriptionId>"]`` |
    | ``orderid=O``     | ``Detail.orderid = O``                |

    ``Detail`` is always ``{"canary": true, "subscriptionId": <marker>,
    ...match fields...}`` — the subscription id is the marker that
    discriminates this registration's canary from a concurrent
    registration's. No PII, no secrets: the only content is the marker and
    the match fields derived from already-validated query values.
    """
    source = parsed_query.get("source")
    if source is not None:
        source_value = source
    elif "component" in parsed_query:
        source_value = f"urn:galaxy:{parsed_query['component']}"
    else:
        source_value = "urn:galaxy:eventhub-canary"

    event_type = parsed_query.get("eventType")
    detail_type = (
        f"galaxy.eventhub.canary.{event_type}"
        if event_type is not None
        else "galaxy.eventhub.canary.ProbeEvent"
    )

    subject = parsed_query.get("subject")
    resources = [subject] if subject is not None else [f"canary:{subscription_id}"]

    detail: dict[str, Any] = {"canary": True, "subscriptionId": str(subscription_id)}
    orderid = parsed_query.get("orderid")
    if orderid is not None:
        detail["orderid"] = orderid

    return {
        "Source": source_value,
        "DetailType": detail_type,
        "Detail": json.dumps(detail, sort_keys=True),
        "Resources": resources,
        "EventBusName": config.event_bus_name(),
        "Time": datetime.now(UTC).isoformat(),
    }


def _activation_timeout() -> TmfApiError:
    """The bounded-window expiry error (TMF-shaped 503, non-empty code/reason)."""
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="DeliveryActivationTimeout",
        message="Delivery rule not verified active within the activation window",
    )


def verify_activation(
    *,
    subscription_id: str,
    rule_name: str,
    parsed_query: dict[str, str],
    deadline: float,
) -> None:
    """Prove delivery is active before the acknowledgment (design › D1).

    Stage A: poll ``describe_rule`` (custom bus — ``EventBusName`` passed,
    the test-eh-3 lesson) until ``State == "ENABLED"``, 0.5 s interval,
    capped at 5 s and bounded by the single activation deadline.

    Stage B: publish the canary and long-poll ``receive_message`` on the
    probe queue (``WaitTimeSeconds=5``, ``VisibilityTimeout=5``,
    ``MaxNumberOfMessages=10``). A message is OURS iff its body JSON has
    ``detail.canary == true`` and ``detail.subscriptionId == <this
    registration's id>``; on match: ``delete_message`` and return.
    Non-matching messages are left alone (they may belong to a concurrent
    registration's canary; the 5 s visibility timeout returns them quickly).
    The canary is RE-PUBLISHED every 2.5 s until observed (m-0353: a
    newly-ENABLED rule takes a few seconds to propagate for matching, so a
    single publish can be delivered nowhere).

    Expiry at any stage — or a canary REJECTED by ``put_events``
    (``FailedEntryCount`` > 0 or an entry ``ErrorCode``: the entry is
    delivered nowhere, so the window would be burned for nothing) — raises
    ``TmfApiError(DOWNSTREAM_UNAVAILABLE, reason="DeliveryActivationTimeout")``
    immediately; the caller compensates and the idempotency key is not
    consumed, so the client retry converges.
    """
    events = deps.get_events()
    sqs = deps.get_sqs()
    bus = config.event_bus_name()

    # Stage A — the rule must report ENABLED.
    stage_a_deadline = min(deadline, _monotonic() + _STAGE_A_BUDGET_S)
    while True:
        described = events.describe_rule(name=rule_name, event_bus_name=bus)
        if str(described.get("State")) == "ENABLED":
            break
        if _monotonic() >= stage_a_deadline:
            raise _activation_timeout()
        _sleep(_ACTIVATION_POLL_INTERVAL_S)

    # Stage B — the canary must be observed end to end on the probe queue.
    entry = synthesize_canary(
        subscription_id=subscription_id, parsed_query=parsed_query
    )
    probe_url = str(sqs.get_queue_url(queue_name=config.probe_queue_name())["QueueUrl"])
    # m-0353: EventBridge takes a few seconds to propagate a newly-ENABLED
    # rule for matching — a SINGLE publish right after stage A can be
    # delivered nowhere (the probe queue stays empty and the registration
    # burns the whole window). The canary is therefore RE-PUBLISHED every
    # _CANARY_REPUT_S until it is observed or the deadline expires; each
    # publish is a distinct event and the subscriptionId marker identifies
    # ours among them (and among a concurrent registration's canaries).
    next_publish = 0.0  # publish immediately on the first iteration
    while _monotonic() < deadline:
        if _monotonic() >= next_publish:
            put_response = events.put_events(entries=[entry])
            # CR-1: a REJECTED canary (EventBridge refuses the entry — e.g.
            # a DetailType over its 128-char limit) is delivered nowhere, so
            # polling would burn the whole activation window for a timeout
            # that is really a fast, diagnosable failure. Fail immediately
            # instead (the caller compensates; the idempotency key is not
            # consumed).
            failed_count = int(put_response.get("FailedEntryCount") or 0)
            entry_errors = [
                str(item.get("ErrorCode"))
                for item in put_response.get("Entries") or []
                if isinstance(item, dict) and item.get("ErrorCode")
            ]
            if failed_count or entry_errors:
                _logger.error(
                    "activation canary rejected by EventBridge; "
                    "failing activation fast",
                    extra={
                        "failed_entry_count": failed_count,
                        "entry_error_codes": entry_errors,
                    },
                )
                raise _activation_timeout()
            next_publish = _monotonic() + _CANARY_REPUT_S
        response = sqs.receive_message(
            queue_url=probe_url,
            max_number_of_messages=_CANARY_MAX_MESSAGES,
            wait_time_seconds=_CANARY_WAIT_SECONDS,
            visibility_timeout=_CANARY_VISIBILITY_TIMEOUT_S,
        )
        for message in response.get("Messages") or []:
            body = message.get("Body")
            if not isinstance(body, str):
                continue
            try:
                parsed = json.loads(body)
            except json.JSONDecodeError:
                continue
            detail = parsed.get("detail")
            if not isinstance(detail, dict):
                continue
            if detail.get("canary") is True and str(
                detail.get("subscriptionId")
            ) == str(subscription_id):
                receipt = message.get("ReceiptHandle")
                if receipt is not None:
                    sqs.delete_message(queue_url=probe_url, receipt_handle=str(receipt))
                return
        # No match yet: loop until the deadline (long-poll blocks ~5 s;
        # the canary is re-published at the _CANARY_REPUT_S cadence).
    raise _activation_timeout()


def verify_delivery_policy(*, queue_name: str, queue_hub_owned: bool) -> None:
    """The hub-owned queue's EventBridge delivery policy read-back (T-17).

    The hub SET the policy on hub-owned queues during provisioning, so it
    verifies it took effect: ``get_queue_attributes(Policy)`` must grant
    ``events.amazonaws.com`` → ``sqs:SendMessage`` on the queue ARN. Missing
    → ``503`` reason ``DeliveryPolicyNotApplied`` (the caller compensates).
    Pre-provisioned queues are NOT enforced — the hub never mutates them
    (the delivered redrive-policy verify is the only pre-provisioned check).
    """
    if not queue_hub_owned:
        return
    sqs = deps.get_sqs()
    queue_url = str(sqs.get_queue_url(queue_name=queue_name)["QueueUrl"])
    response = sqs.get_queue_attributes(queue_url=queue_url, attribute_names=["Policy"])
    raw = (response.get("Attributes") or {}).get("Policy")
    policy: dict[str, Any] = {}
    if raw:
        try:
            loaded = json.loads(str(raw))
            if isinstance(loaded, dict):
                policy = loaded
        except json.JSONDecodeError:
            policy = {}

    expected_arn = queue_arn(queue_name)
    for statement in policy.get("Statement") or []:
        if not isinstance(statement, dict) or statement.get("Effect") != "Allow":
            continue
        principal = statement.get("Principal")
        services = (
            principal.get("Service") if isinstance(principal, dict) else principal
        )
        if not isinstance(services, list):
            services = [services]
        if "events.amazonaws.com" not in {str(item) for item in services}:
            continue
        action = statement.get("Action")
        actions = action if isinstance(action, list) else [action]
        if "sqs:SendMessage" not in {str(item) for item in actions}:
            continue
        resource = statement.get("Resource")
        resources = resource if isinstance(resource, list) else [resource]
        if expected_arn in {str(item) for item in resources}:
            return
    raise TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="DeliveryPolicyNotApplied",
        message="EventBridge delivery policy missing on the hub-owned delivery queue",
    )


def swap_targets(*, rule_name: str, consumer_queue_arn: str) -> None:
    """Attach the consumer target, then detach the probe (design › D1).

    Add-first ordering: there is never a zero-target window. A failure at
    either step raises → the caller compensates with ``DeleteRule`` (which
    removes both targets) → the retry recreates the rule fresh.
    """
    events = deps.get_events()
    bus = config.event_bus_name()
    role_arn = os.environ.get("GALAXY_EVENT_RULE_ROLE_ARN") or None
    target: dict[str, Any] = {"Id": "delivery", "Arn": consumer_queue_arn}
    if role_arn:
        target["RoleArn"] = role_arn
    events.put_targets(rule=rule_name, event_bus_name=bus, targets=[target])
    events.remove_targets(rule=rule_name, event_bus_name=bus, ids=["probe"])


def _rule_arn(rule_name: str) -> str:
    """The custom-bus rule ARN (the ``ListTagsForResource`` resource form)."""
    return (
        f"arn:aws:events:{config.aws_region()}:{deps.get_account_id()}"
        f":rule/{config.event_bus_name()}/{rule_name}"
    )


def reconcile_rules_once() -> dict[str, int]:
    """One orphaned-rule reconciliation pass (design › D3, ADR-0011).

    Paginated ``ListRules(NamePrefix="galaxy-eventhub-", EventBusName)``;
    per rule (per-rule try/except containment): the ``owner=event-hub`` tag
    is required (foreign rules are kept), the consumer id is derived from the
    rule name minus the prefix and grammar-checked (invalid → skipped), and
    a consumer-scoped DSQL lookup of an ACTIVE row keeps the rule. Otherwise
    the rule is deleted (``ResourceNotFoundException`` = already gone) and
    metriced ``OrphanRulesDeleted``. Returns ``{rules_seen, orphans_deleted,
    errors}`` for the run record.
    """
    events = deps.get_events()
    bus = config.event_bus_name()
    prefix = f"{config.queue_prefix()}-"
    rules_seen = 0
    orphans_deleted = 0
    errors = 0
    next_token: str | None = None
    while True:
        response = events.list_rules(
            name_prefix=prefix, event_bus_name=bus, next_token=next_token
        )
        for rule in response.get("Rules") or []:
            rules_seen += 1
            name = str(rule.get("Name") or "")
            try:
                tags_response = events.list_tags_for_resource(
                    resource_arn=str(rule.get("Arn") or _rule_arn(name))
                )
                tags = {
                    str(tag.get("Key")): str(tag.get("Value"))
                    for tag in tags_response.get("Tags") or []
                }
                if tags.get(OWNER_TAG_KEY) != OWNER_TAG_VALUE:
                    continue  # foreign rule — kept
                consumer_id = name[len(prefix) :] if name.startswith(prefix) else ""
                if not _CONSUMER_ID_RE.match(consumer_id):
                    _logger.warning(
                        "reconciliation skipped a rule with an invalid consumer id",
                        extra={"rule": name[:128]},
                    )
                    continue

                def _active_row_exists(conn: Any, _consumer: str = consumer_id) -> bool:
                    # The default binds the loop variable (B023): the
                    # consumer-scoped lookup runs in its own transaction.
                    return bool(
                        _rows_of(
                            conn.execute(
                                SELECT_ACTIVE_BY_CONSUMER, (_consumer, "active")
                            )
                        )
                    )

                if transaction(_active_row_exists, provider=deps.get_provider()):
                    continue  # an active registration exists — kept
                try:
                    # m-0346: an orphan rule still carries its delivery
                    # target — remove the targets before DeleteRule.
                    _remove_rule_targets(events, name=name, event_bus_name=bus)
                    events.delete_rule(name=name, event_bus_name=bus)
                except ClientError as exc:
                    code = str(exc.response.get("Error", {}).get("Code", ""))
                    if code != "ResourceNotFoundException":
                        raise
                orphans_deleted += 1
                _metrics.add_metric("OrphanRulesDeleted", "Count", 1)
                _logger.info(
                    "orphaned hub-owned rule deleted (no active registration)",
                    extra={"rule": name, "consumer_id": consumer_id},
                )
            except Exception:
                # Per-rule containment: one rule's failure never aborts the
                # pass (the republish path is the critical path).
                errors += 1
                _logger.exception(
                    "rule reconciliation failed for one rule; continuing",
                    extra={"rule": name[:128]},
                )
        next_token = response.get("NextToken")
        if not next_token:
            break
    return {
        "rules_seen": rules_seen,
        "orphans_deleted": orphans_deleted,
        "errors": errors,
    }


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
