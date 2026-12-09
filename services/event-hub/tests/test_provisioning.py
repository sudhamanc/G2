"""Unit tests for the provisioning/retirement domain (task 3.4).

Covers the task verify clauses: rule-pattern derivation for every query key
and the empty query; retirement ordering and its retry-convergence;
ownership-tag-gated deletion; and the compensation path (exercised through
``subscriptions.register_listener`` in test_subscriptions — the row → retired
transition and the unconsumed idempotency key).
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from botocore.exceptions import ClientError
from conftest import FakeEventBridge, FakeSqs
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from event_hub import deps
from event_hub.provisioning import (
    delete_delivery_rule,
    delete_hub_queues,
    derive_rule_pattern,
    ensure_rule,
    provision_subscription,
    swap_targets,
    synthesize_canary,
    validate_callback,
    validate_query,
    verify_activation,
    verify_delivery_policy,
)

# --------------------------------------------------------------------------
# Rule-pattern derivation (every query key + the empty query)
# --------------------------------------------------------------------------


def test_pattern_component_key() -> None:
    assert derive_rule_pattern({"component": "product-ordering"}) == {
        "source": [{"prefix": "urn:galaxy:product-ordering"}]
    }


def test_pattern_event_type_key() -> None:
    assert derive_rule_pattern({"eventType": "ProductOrderStateChangeEvent"}) == {
        "detail-type": [{"suffix": ".ProductOrderStateChangeEvent"}]
    }


def test_pattern_subject_key() -> None:
    assert derive_rule_pattern({"subject": "po-1"}) == {"resources": ["po-1"]}


def test_pattern_orderid_key() -> None:
    assert derive_rule_pattern({"orderid": "po-1"}) == {"detail": {"orderid": ["po-1"]}}


def test_pattern_source_key_exact() -> None:
    assert derive_rule_pattern({"source": "urn:galaxy:demo"}) == {
        "source": ["urn:galaxy:demo"]
    }


def test_pattern_empty_query_matches_all() -> None:
    assert derive_rule_pattern({}) == {"source": [{"prefix": "urn:galaxy:"}]}


def test_pattern_and_ed_all_keys() -> None:
    pattern = derive_rule_pattern(
        {
            "component": "product-ordering",
            "eventType": "ProductOrderStateChangeEvent",
            "subject": "po-1",
            "orderid": "po-1",
            "source": "urn:galaxy:product-ordering",
        }
    )
    assert pattern == {
        # The exact source wins deterministically over the component prefix
        # (fixed key order — the caller's pair order cannot change it).
        "source": ["urn:galaxy:product-ordering"],
        "detail-type": [{"suffix": ".ProductOrderStateChangeEvent"}],
        "resources": ["po-1"],
        "detail": {"orderid": ["po-1"]},
    }


def test_pattern_is_a_json_structure_not_concatenation() -> None:
    # A value that would inject into a string-concatenated pattern is inert:
    # the pattern is a dict, serialized with json.dumps only at the API call.
    evil = 'x","detail-type":["pwned'
    pattern = derive_rule_pattern({"eventType": evil})
    assert pattern == {"detail-type": [{"suffix": f".{evil}"}]}
    serialized = json.dumps(pattern, sort_keys=True)
    assert json.loads(serialized)["detail-type"] == [{"suffix": f".{evil}"}]


# --------------------------------------------------------------------------
# Callback + query grammar
# --------------------------------------------------------------------------


def test_validate_callback_accepts_pinned_grammar() -> None:
    assert validate_callback("sqs:demo-consumer") == "demo-consumer"
    assert validate_callback("sqs:a1") == "a1"


def test_validate_callback_rejects_https_and_malformed() -> None:
    for bad in (
        "https://example.com/hook",
        "http://example.com/hook",
        "sqs:Demo-Consumer",  # uppercase
        "sqs:-leading-dash",
        "sqs:",
        "webhook:demo",
        "",
    ):
        with pytest.raises(TmfApiError) as excinfo:
            validate_callback(bad)
        assert excinfo.value.reason == "InvalidCallback"
        assert excinfo.value.code == "400"


def test_validate_query_parses_and_url_decodes() -> None:
    parsed = validate_query("eventType=ProductOrderStateChangeEvent&orderid=po%2D1")
    assert parsed == {"eventType": "ProductOrderStateChangeEvent", "orderid": "po-1"}
    assert validate_query("") == {}


def test_validate_query_rejects_unknown_key() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        validate_query("eventCategory=security")
    assert excinfo.value.reason == "InvalidQuery"
    assert "eventCategory" in (excinfo.value.message or "")


def test_validate_query_rejects_empty_value() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        validate_query("subject=")
    assert excinfo.value.reason == "InvalidQuery"


def test_validate_query_rejects_duplicate_key() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        validate_query("subject=po-1&subject=po-2")
    assert excinfo.value.reason == "InvalidQuery"


def test_validate_query_rejects_malformed_syntax() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        validate_query("just-a-bare-word")
    assert excinfo.value.reason == "InvalidQuery"


def test_validate_query_bounds() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        validate_query(f"subject={'s' * 257}")
    assert excinfo.value.reason == "InvalidQuery"
    with pytest.raises(TmfApiError) as excinfo:
        validate_query("subject=" + "s" * 2048)
    assert excinfo.value.reason == "InvalidQuery"


# --------------------------------------------------------------------------
# ensure_rule: idempotency + describe-and-verify
# --------------------------------------------------------------------------


def test_ensure_rule_creates_with_pattern_and_tags() -> None:
    events = FakeEventBridge()
    ensure_rule(
        events,
        name="galaxy-eventhub-rule-sub-1",
        bus_name="galaxy-events",
        pattern={"source": [{"prefix": "urn:galaxy:"}]},
        target_arn="arn:aws:sqs:us-east-2:123456789012:galaxy-eventhub-demo",
        target_id="probe",
    )
    rule = events.rules["galaxy-eventhub-rule-sub-1"]
    assert rule["EventBusName"] == "galaxy-events"
    assert rule["Tags"]["owner"] == "event-hub"
    assert rule["Targets"][0]["Arn"].endswith("galaxy-eventhub-demo")


def test_ensure_rule_already_exists_same_pattern_converges() -> None:
    events = FakeEventBridge()
    pattern = {"detail": {"orderid": ["po-1"]}}
    ensure_rule(
        events,
        name="rule-1",
        bus_name="galaxy-events",
        pattern=pattern,
        target_arn="arn:aws:sqs:us-east-2:123456789012:q",
        target_id="probe",
    )
    # A retry (same registration, same derived pattern) converges: the
    # ConflictException is describe-and-verified, then treated as success.
    ensure_rule(
        events,
        name="rule-1",
        bus_name="galaxy-events",
        pattern=pattern,
        target_arn="arn:aws:sqs:us-east-2:123456789012:q",
        target_id="probe",
    )
    assert len(events.rules) == 1


def test_ensure_rule_conflicting_pattern_is_an_error() -> None:
    events = FakeEventBridge()
    ensure_rule(
        events,
        name="rule-1",
        bus_name="galaxy-events",
        pattern={"source": [{"prefix": "urn:galaxy:"}]},
        target_arn="arn:aws:sqs:us-east-2:123456789012:q",
        target_id="probe",
    )
    with pytest.raises(RuntimeError):
        ensure_rule(
            events,
            name="rule-1",
            bus_name="galaxy-events",
            pattern={"source": ["urn:galaxy:demo"]},
            target_arn="arn:aws:sqs:us-east-2:123456789012:q",
            target_id="probe",
        )


# --------------------------------------------------------------------------
# provision_subscription: ownership + pre-provisioned verification
# --------------------------------------------------------------------------


def test_provision_hub_owned_sets_redrive_policy() -> None:
    sqs = FakeSqs()
    events = FakeEventBridge()
    deps.set_sqs(sqs)
    deps.set_events(events)
    record = provision_subscription(
        subscription_id="sub-1",
        consumer_id="demo-consumer",
        parsed_query={"orderid": "po-1"},
    )
    assert record["queue_name"] == "galaxy-eventhub-demo-consumer"
    assert record["dlq_name"] == "galaxy-eventhub-demo-consumer-dlq"
    # rc-2: the rule name is deterministic per consumer (retry-stable and
    # re-derivable even if the row's rule_name column is NULL).
    assert record["rule_name"] == "galaxy-eventhub-demo-consumer"
    assert record["queue_hub_owned"] is True
    # The rule targets ONLY the shared probe queue during registration
    # (design › D1): the consumer target is attached only by swap_targets.
    rule = events.rules[record["rule_name"]]
    assert rule["Targets"] == [
        {
            "Id": "probe",
            "Arn": "arn:aws:sqs:us-east-2:123456789012:galaxy-eventhub-_probe",
        }
    ]
    # The hub created the queue (owner tag) → it sets the redrive policy.
    policy = json.loads(
        sqs.queues["galaxy-eventhub-demo-consumer"]["attributes"]["RedrivePolicy"]
    )
    assert policy["maxReceiveCount"] == "5"
    assert policy["deadLetterTargetArn"].endswith("galaxy-eventhub-demo-consumer-dlq")


def test_provision_preprovisioned_queue_is_verified_not_mutated() -> None:
    sqs = FakeSqs()
    events = FakeEventBridge()
    deps.set_sqs(sqs)
    deps.set_events(events)
    # The consumer's stack pre-provisioned the queue + DLQ (no owner tag).
    sqs.seed_queue(
        "galaxy-eventhub-demo-consumer",
        attributes={
            "RedrivePolicy": json.dumps(
                {"maxReceiveCount": "5", "deadLetterTargetArn": "arn:aws:sqs:x:y:dlq"}
            )
        },
        tags={"project": "galaxy", "component": "demo"},
    )
    sqs.seed_queue("galaxy-eventhub-demo-consumer-dlq")
    record = provision_subscription(
        subscription_id="sub-1",
        consumer_id="demo-consumer",
        parsed_query={},
    )
    assert record["queue_hub_owned"] is False
    # The pre-provisioned policy is untouched (the hub never mutates a queue
    # it does not own).
    policy = json.loads(
        sqs.queues["galaxy-eventhub-demo-consumer"]["attributes"]["RedrivePolicy"]
    )
    assert policy["deadLetterTargetArn"] == "arn:aws:sqs:x:y:dlq"


def test_provision_hub_owned_sets_eventbridge_delivery_policy() -> None:
    """test-eh-2 (blocker): a hub-owned delivery queue must carry the
    EventBridge delivery resource policy — Allow events.amazonaws.com
    sqs:SendMessage on the queue ARN, restricted to this account over TLS
    (mirroring the CDK demo-queue policy). Without it the bus rule's target
    cannot SendMessage and the listener receives NOTHING despite an ENABLED
    rule with the right pattern+target."""
    sqs = FakeSqs()
    events = FakeEventBridge()
    deps.set_sqs(sqs)
    deps.set_events(events)
    provision_subscription(
        subscription_id="sub-1",
        consumer_id="demo-consumer",
        parsed_query={},
    )
    raw_policy = sqs.queues["galaxy-eventhub-demo-consumer"]["attributes"]["Policy"]
    policy = json.loads(raw_policy)
    assert policy["Version"] == "2012-10-17"
    statement = policy["Statement"][0]
    assert statement["Effect"] == "Allow"
    assert statement["Principal"] == {"Service": "events.amazonaws.com"}
    assert statement["Action"] == "sqs:SendMessage"
    assert statement["Resource"].endswith("galaxy-eventhub-demo-consumer")
    assert statement["Condition"]["StringEquals"]["aws:SourceAccount"] == "123456789012"
    assert statement["Condition"]["Bool"]["aws:SecureTransport"] == "true"
    # The redrive policy is set alongside (one SetQueueAttributes call).
    redrive = json.loads(
        sqs.queues["galaxy-eventhub-demo-consumer"]["attributes"]["RedrivePolicy"]
    )
    assert redrive["maxReceiveCount"] == "5"


def test_preprovisioned_queue_delivery_policy_is_not_mutated() -> None:
    """test-eh-2: a pre-provisioned (non-hub-owned) queue already carries the
    CDK delivery policy — the hub must not mutate it."""
    sqs = FakeSqs()
    events = FakeEventBridge()
    deps.set_sqs(sqs)
    deps.set_events(events)
    cdk_policy = json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": {"Service": "events.amazonaws.com"},
                    "Action": "sqs:SendMessage",
                    "Resource": "arn:aws:sqs:us-east-2:123456789012:galaxy-eventhub-demo-consumer",
                }
            ],
        }
    )
    sqs.seed_queue(
        "galaxy-eventhub-demo-consumer",
        attributes={
            "RedrivePolicy": json.dumps(
                {"maxReceiveCount": "5", "deadLetterTargetArn": "arn:aws:sqs:x:y:dlq"}
            ),
            "Policy": cdk_policy,
        },
        tags={"project": "galaxy", "component": "demo"},
    )
    sqs.seed_queue("galaxy-eventhub-demo-consumer-dlq")
    provision_subscription(
        subscription_id="sub-1",
        consumer_id="demo-consumer",
        parsed_query={},
    )
    # The CDK policy is byte-identical (the hub never touches a queue it does
    # not own).
    assert (
        sqs.queues["galaxy-eventhub-demo-consumer"]["attributes"]["Policy"]
        == cdk_policy
    )


def test_provision_preprovisioned_without_dead_letter_is_rejected() -> None:
    sqs = FakeSqs()
    events = FakeEventBridge()
    deps.set_sqs(sqs)
    deps.set_events(events)
    sqs.seed_queue("galaxy-eventhub-demo-consumer", tags={"project": "galaxy"})
    sqs.seed_queue("galaxy-eventhub-demo-consumer-dlq")
    with pytest.raises(TmfApiError) as excinfo:
        provision_subscription(
            subscription_id="sub-1",
            consumer_id="demo-consumer",
            parsed_query={},
        )
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "ConsumerQueueMissingDeadLetter"


def test_provision_preprovisioned_wrong_receive_count_is_rejected() -> None:
    sqs = FakeSqs()
    events = FakeEventBridge()
    deps.set_sqs(sqs)
    deps.set_events(events)
    sqs.seed_queue(
        "galaxy-eventhub-demo-consumer",
        attributes={
            "RedrivePolicy": json.dumps(
                {"maxReceiveCount": "10", "deadLetterTargetArn": "arn:x"}
            )
        },
        tags={"project": "galaxy"},
    )
    sqs.seed_queue("galaxy-eventhub-demo-consumer-dlq")
    with pytest.raises(TmfApiError) as excinfo:
        provision_subscription(
            subscription_id="sub-1",
            consumer_id="demo-consumer",
            parsed_query={},
        )
    assert excinfo.value.reason == "ConsumerQueueMissingDeadLetter"


# --------------------------------------------------------------------------
# Retirement helpers: ordering support + ownership-gated deletion
# --------------------------------------------------------------------------


def test_delete_delivery_rule_removes_the_rule() -> None:
    """ADR-0014: DeleteRule replaces DisableRule — the rule is REMOVED (the
    deterministic per-consumer name is freed; no orphaned rules accumulate).
    m-0346: the rule's targets are removed FIRST (real EventBridge rejects
    DeleteRule while any target remains)."""
    timeline: list[str] = []
    events = FakeEventBridge(timeline)
    deps.set_events(events)
    events.create_rule(
        name="galaxy-eventhub-rule-sub-1",
        event_bus_name="galaxy-events",
        event_pattern="{}",
        targets=[{"Id": "delivery", "Arn": "arn:aws:sqs:us-east-2:123456789012:q"}],
    )
    delete_delivery_rule(rule_name="galaxy-eventhub-rule-sub-1")
    assert events.deleted_rules == ["galaxy-eventhub-rule-sub-1"]
    assert "galaxy-eventhub-rule-sub-1" not in events.rules
    # Ordering (m-0346): ListTargetsByRule → RemoveTargets → DeleteRule
    # (the create_rule mark precedes the delete sequence).
    assert timeline[1:] == [
        "list_targets_by_rule:galaxy-eventhub-rule-sub-1",
        "remove_targets:galaxy-eventhub-rule-sub-1",
        "delete_rule:galaxy-eventhub-rule-sub-1",
    ]
    assert events.remove_targets_calls[0]["ids"] == ["delivery"]


def test_delete_rule_with_targets_raises_in_the_fake() -> None:
    """m-0346 / m-0015 lesson: the fake enforces the real-API constraint —
    DeleteRule on a rule that still has targets raises ValidationException,
    so this whole class is a unit-test catch."""
    from botocore.exceptions import ClientError as _ClientError

    events = FakeEventBridge()
    deps.set_events(events)
    events.create_rule(
        name="galaxy-eventhub-rule-sub-1",
        event_bus_name="galaxy-events",
        event_pattern="{}",
        targets=[{"Id": "delivery", "Arn": "arn:aws:sqs:us-east-2:123456789012:q"}],
    )
    with pytest.raises(_ClientError) as excinfo:
        events.delete_rule(
            name="galaxy-eventhub-rule-sub-1", event_bus_name="galaxy-events"
        )
    code = excinfo.value.response.get("Error", {}).get("Code", "")
    assert code == "ValidationException"


def test_delete_delivery_rule_resource_not_found_is_success() -> None:
    # Idempotent: the rule is already gone (retry convergence).
    events = FakeEventBridge()
    deps.set_events(events)
    delete_delivery_rule(rule_name="galaxy-eventhub-never-existed")  # no raise


def test_delete_and_describe_target_the_custom_bus() -> None:
    """test-eh-3: delete_rule and describe_rule must carry the custom bus
    name — without EventBusName EventBridge searches the DEFAULT bus and
    raises ResourceNotFoundException (every unregister 500'd, and the
    RuleAlreadyExists retry path broke)."""
    events = FakeEventBridge()
    deps.set_events(events)

    delete_delivery_rule(rule_name="galaxy-eventhub-demo-consumer")
    delete_call = next(c for c in events.rule_calls if c["op"] == "delete_rule")
    assert delete_call["event_bus_name"] == "galaxy-events"

    # The RuleAlreadyExists retry path describes on the custom bus too.
    pattern = {"source": [{"prefix": "urn:galaxy:"}]}
    ensure_rule(
        events,
        name="galaxy-eventhub-demo-consumer",
        bus_name="galaxy-events",
        pattern=pattern,
        target_arn="arn:aws:sqs:us-east-2:123456789012:q",
        target_id="probe",
    )
    ensure_rule(  # second call → ConflictException → describe-and-verify
        events,
        name="galaxy-eventhub-demo-consumer",
        bus_name="galaxy-events",
        pattern=pattern,
        target_arn="arn:aws:sqs:us-east-2:123456789012:q",
        target_id="probe",
    )
    describe_calls = [c for c in events.rule_calls if c["op"] == "describe_rule"]
    assert describe_calls
    assert all(c["event_bus_name"] == "galaxy-events" for c in describe_calls)


def test_delete_hub_queues_deletes_both() -> None:
    sqs = FakeSqs()
    deps.set_sqs(sqs)
    sqs.seed_queue("galaxy-eventhub-demo-consumer")
    sqs.seed_queue("galaxy-eventhub-demo-consumer-dlq")
    delete_hub_queues(
        queue_name="galaxy-eventhub-demo-consumer",
        dlq_name="galaxy-eventhub-demo-consumer-dlq",
    )
    assert sqs.deleted == [
        "galaxy-eventhub-demo-consumer",
        "galaxy-eventhub-demo-consumer-dlq",
    ]


def test_delete_hub_queues_skips_missing_queues() -> None:
    # Retry convergence: a queue that no longer exists is already gone.
    sqs = FakeSqs()
    deps.set_sqs(sqs)
    sqs.seed_queue("galaxy-eventhub-demo-consumer")
    delete_hub_queues(
        queue_name="galaxy-eventhub-demo-consumer",
        dlq_name="galaxy-eventhub-demo-consumer-dlq",
    )
    assert sqs.deleted == ["galaxy-eventhub-demo-consumer"]


def test_delete_hub_queues_propagates_unexpected_errors() -> None:
    sqs = FakeSqs()
    deps.set_sqs(sqs)
    sqs.delete_error = ClientError(
        {"Error": {"Code": "InternalError", "Message": "boom"}}, "DeleteQueue"
    )
    sqs.seed_queue("q1")
    with pytest.raises(ClientError):
        delete_hub_queues(queue_name="q1", dlq_name="q1-dlq")


# --------------------------------------------------------------------------
# DEF-6.2-1: _ensure_queue — the SQS queue-name cooldown backstop
# --------------------------------------------------------------------------


class _CooldownSqs(FakeSqs):
    """FakeSqs whose CreateQueue reports SQS's 60 s post-deletion cooldown
    (the error moto does NOT simulate — board m-0366)."""

    def create_queue(
        self,
        *,
        queue_name: str,
        attributes: dict[str, str] | None = None,
        tags: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        raise ClientError(
            {
                "Error": {
                    # The wire code (botocore's error-factory name strips the
                    # AWS.SimpleQueueService prefix — the board m-0366 log
                    # shows both forms).
                    "Code": "AWS.SimpleQueueService.QueueDeletedRecently",
                    "Message": (
                        "You must wait 60 seconds after deleting a queue "
                        "before you can create another with the same name."
                    ),
                }
            },
            "CreateQueue",
        )


def test_ensure_queue_maps_queue_deleted_recently_to_a_tmf_503() -> None:
    """DEF-6.2-1: a re-registration landing inside SQS's 60 s queue-name
    cooldown must surface as a TMF-shaped RETRYABLE 503 (DOWNSTREAM_UNAVAILABLE,
    reason QueueNameInCooldown) — never an unhandled 500 (the raw botocore
    ClientError is not a TmfApiError and used to escape as a 500)."""
    from event_hub.provisioning import _ensure_queue

    sqs = _CooldownSqs()
    deps.set_sqs(sqs)
    with pytest.raises(TmfApiError) as excinfo:
        _ensure_queue(sqs, "galaxy-eventhub-demo-consumer", 345600)
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "QueueNameInCooldown"
    assert excinfo.value.code == "503"


def test_ensure_queue_still_resolves_an_existing_queue() -> None:
    """The QueueAlreadyExists/QueueNameExists path (a pre-provisioned queue
    with a different attribute set) still resolves via GetQueueUrl — the
    cooldown backstop did not break the ensure-idempotent contract."""
    from event_hub.provisioning import _ensure_queue

    class _NameExistsSqs(FakeSqs):
        def create_queue(
            self,
            *,
            queue_name: str,
            attributes: dict[str, str] | None = None,
            tags: dict[str, str] | None = None,
        ) -> dict[str, Any]:
            raise ClientError(
                {
                    "Error": {
                        "Code": "QueueNameExists",
                        "Message": "Queue already exists with different attributes.",
                    }
                },
                "CreateQueue",
            )

    sqs = _NameExistsSqs()
    sqs.seed_queue("galaxy-eventhub-demo-consumer")
    deps.set_sqs(sqs)
    url = _ensure_queue(sqs, "galaxy-eventhub-demo-consumer", 345600)
    assert url.endswith("galaxy-eventhub-demo-consumer")


# --------------------------------------------------------------------------
# Canary synthesis (task 3.2 — table-driven over the five query keys + empty)
# --------------------------------------------------------------------------


def _matches_pattern(entry: dict[str, Any], pattern: dict[str, Any]) -> bool:
    """A minimal EventBridge pattern matcher: proves the canary matches the
    derived rule pattern field for field (the task's verify clause)."""
    source = entry.get("Source", "")
    for fragment in pattern.get("source", []):
        if isinstance(fragment, str):
            if source != fragment:
                return False
        elif isinstance(fragment, dict) and "prefix" in fragment:
            if not source.startswith(str(fragment["prefix"])):
                return False
        else:
            return False
    detail_type = entry.get("DetailType", "")
    for fragment in pattern.get("detail-type", []):
        if isinstance(fragment, dict) and "suffix" in fragment:
            if not detail_type.endswith(str(fragment["suffix"])):
                return False
        elif isinstance(fragment, str):
            if detail_type != fragment:
                return False
        else:
            return False
    resources = entry.get("Resources") or []
    for fragment in pattern.get("resources", []):
        if fragment not in resources:
            return False
    detail = json.loads(entry["Detail"]) if isinstance(entry.get("Detail"), str) else {}
    for key, values in (pattern.get("detail") or {}).items():
        if not isinstance(values, list) or detail.get(key) != values[0]:
            return False
    return True


@pytest.mark.parametrize(
    "parsed_query",
    [
        {},
        {"component": "product-ordering"},
        {"eventType": "ProductOrderStateChangeEvent"},
        {"subject": "po-1"},
        {"orderid": "po-1"},
        {"source": "urn:galaxy:demo"},
        {"component": "product-ordering", "source": "urn:galaxy:demo"},
        {
            "component": "product-ordering",
            "eventType": "ProductOrderStateChangeEvent",
            "subject": "po-1",
            "orderid": "po-1",
        },
    ],
)
def test_canary_matches_the_derived_pattern(parsed_query: dict[str, str]) -> None:
    subscription_id = "7c9e6679-7425-40de-963d-4a4f31a21c11"
    entry = synthesize_canary(
        subscription_id=subscription_id, parsed_query=parsed_query
    )
    pattern = derive_rule_pattern(parsed_query)
    assert _matches_pattern(entry, pattern), (
        f"canary {entry} does not match pattern {pattern}"
    )


def test_canary_detail_carries_marker_and_no_pii() -> None:
    subscription_id = "7c9e6679-7425-40de-963d-4a4f31a21c11"
    entry = synthesize_canary(
        subscription_id=subscription_id,
        parsed_query={"eventType": "ProductOrderStateChangeEvent", "orderid": "po-1"},
    )
    detail = json.loads(entry["Detail"])
    assert detail["canary"] is True
    assert detail["subscriptionId"] == subscription_id
    assert detail["orderid"] == "po-1"
    # No PII, no secrets: the only content is the marker + match fields.
    assert set(detail) == {"canary", "subscriptionId", "orderid"}
    assert entry["DetailType"] == "galaxy.eventhub.canary.ProductOrderStateChangeEvent"
    assert entry["EventBusName"] == "galaxy-events"


def test_canary_defaults_per_query_shape() -> None:
    sid = "sub-1"
    entry = synthesize_canary(subscription_id=sid, parsed_query={})
    assert entry["Source"] == "urn:galaxy:eventhub-canary"
    assert entry["DetailType"] == "galaxy.eventhub.canary.ProbeEvent"
    assert entry["Resources"] == [f"canary:{sid}"]
    entry = synthesize_canary(subscription_id=sid, parsed_query={"component": "po"})
    assert entry["Source"] == "urn:galaxy:po"
    entry = synthesize_canary(subscription_id=sid, parsed_query={"source": "urn:x"})
    assert entry["Source"] == "urn:x"
    entry = synthesize_canary(subscription_id=sid, parsed_query={"subject": "po-1"})
    assert entry["Resources"] == ["po-1"]


def test_canary_is_a_json_structure_not_concatenation() -> None:
    # A value that would inject into a string-concatenated envelope is inert.
    evil = 'x","detail-type":["pwned'
    entry = synthesize_canary(subscription_id="sub-1", parsed_query={"eventType": evil})
    detail = json.loads(entry["Detail"])
    assert detail["canary"] is True
    assert entry["DetailType"] == f"galaxy.eventhub.canary.{evil}"


# --------------------------------------------------------------------------
# verify_activation (task 3.3 — stage A / stage B, bounded window)
# --------------------------------------------------------------------------


class FakeClock:
    """A monotonic clock the tests advance (monkeypatched into the module)."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class ClockSqs(FakeSqs):
    """FakeSqs whose empty long-poll advances the clock (the real
    WaitTimeSeconds=5 blocks ~5 s)."""

    def __init__(self, clock: FakeClock) -> None:
        super().__init__()
        self._clock = clock

    def receive_message(self, **kwargs: Any) -> dict[str, Any]:
        result = super().receive_message(**kwargs)
        if not result.get("Messages"):
            self._clock.sleep(float(kwargs.get("wait_time_seconds", 5)))
        return result


def _wire_activation(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    clock = FakeClock()
    monkeypatch.setattr("event_hub.provisioning._monotonic", clock.monotonic)
    monkeypatch.setattr("event_hub.provisioning._sleep", clock.sleep)
    return clock


def _seed_probe(sqs: FakeSqs) -> None:
    from event_hub import config

    sqs.seed_queue(
        config.probe_queue_name(), tags={"owner": "event-hub", "project": "galaxy"}
    )


def test_verify_activation_happy_path(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _wire_activation(monkeypatch)
    sqs = FakeSqs()
    events = FakeEventBridge()
    deps.set_sqs(sqs)
    deps.set_events(events)
    _seed_probe(sqs)

    def _sink(bodies: list[dict[str, Any]]) -> None:
        sqs.seed_messages(
            "galaxy-eventhub-_probe",
            [sqs.message(f"canary-{i}", b) for i, b in enumerate(bodies)],
        )

    events.canary_sink = _sink
    events.create_rule(
        name="galaxy-eventhub-demo-consumer",
        event_bus_name="galaxy-events",
        event_pattern="{}",
        targets=[{"Id": "probe", "Arn": "arn:aws:sqs:us-east-2:123456789012:probe"}],
    )
    verify_activation(
        subscription_id="sub-1",
        rule_name="galaxy-eventhub-demo-consumer",
        parsed_query={"eventType": "ProductOrderStateChangeEvent"},
        deadline=clock.monotonic() + 20,
    )
    # The canary was published and consumed (deleted from the probe queue).
    assert len(events.put_events_calls) == 1
    entry = events.put_events_calls[0][0]
    assert json.loads(entry["Detail"])["subscriptionId"] == "sub-1"
    assert sqs.messages.get("galaxy-eventhub-_probe") == []


def test_verify_activation_stage_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    # The rule never reports ENABLED → stage A expires (≤5 s) → 503.
    clock = _wire_activation(monkeypatch)
    sqs = FakeSqs()
    events = FakeEventBridge()
    deps.set_sqs(sqs)
    deps.set_events(events)
    _seed_probe(sqs)
    events.enabled_after_polls = 100  # never ENABLED within the budget
    events.create_rule(
        name="galaxy-eventhub-demo-consumer",
        event_bus_name="galaxy-events",
        event_pattern="{}",
        targets=[],
    )
    start = clock.monotonic()
    with pytest.raises(TmfApiError) as excinfo:
        verify_activation(
            subscription_id="sub-1",
            rule_name="galaxy-eventhub-demo-consumer",
            parsed_query={},
            deadline=start + 20,
        )
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "DeliveryActivationTimeout"
    assert excinfo.value.code == "503"
    # Stage A is capped at 5 s (not the full 20 s budget).
    assert clock.monotonic() - start <= 5.0
    # The canary was never published (stage A failed first).
    assert events.put_events_calls == []


def test_verify_activation_stage_b_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    # The rule is ENABLED but the canary is never delivered → stage B expires.
    clock = _wire_activation(monkeypatch)
    sqs = ClockSqs(clock)
    events = FakeEventBridge()
    deps.set_sqs(sqs)
    deps.set_events(events)
    _seed_probe(sqs)
    events.canary_delivered = False
    events.create_rule(
        name="galaxy-eventhub-demo-consumer",
        event_bus_name="galaxy-events",
        event_pattern="{}",
        targets=[],
    )
    start = clock.monotonic()
    with pytest.raises(TmfApiError) as excinfo:
        verify_activation(
            subscription_id="sub-1",
            rule_name="galaxy-eventhub-demo-consumer",
            parsed_query={},
            deadline=start + 20,
        )
    assert excinfo.value.reason == "DeliveryActivationTimeout"
    # The whole bounded window elapsed (stage B took the remainder)...
    assert clock.monotonic() - start >= 12.0
    # ...and the canary was RE-PUBLISHED during the window (m-0353: a single
    # publish races the EventBridge rule-propagation delay).
    assert len(events.put_events_calls) > 1


def test_verify_activation_reputs_canary_until_observed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """m-0353: EventBridge takes a few seconds to propagate a newly-ENABLED
    rule for matching — the canary published before propagation is delivered
    nowhere. The activation check RE-PUBLISHES it until observed: here the
    fake delivers only after the second publish, so the first two publishes
    are delivered nowhere and the third is observed."""
    clock = _wire_activation(monkeypatch)
    sqs = ClockSqs(clock)
    events = FakeEventBridge()
    deps.set_sqs(sqs)
    deps.set_events(events)
    _seed_probe(sqs)
    events.canary_deliver_after_puts = 2  # propagation delay: 2 empty publishes

    def _sink(bodies: list[dict[str, Any]]) -> None:
        sqs.seed_messages(
            "galaxy-eventhub-_probe",
            [sqs.message(f"canary-{i}", b) for i, b in enumerate(bodies)],
        )

    events.canary_sink = _sink
    events.create_rule(
        name="galaxy-eventhub-demo-consumer",
        event_bus_name="galaxy-events",
        event_pattern="{}",
        targets=[],
    )
    verify_activation(
        subscription_id="sub-1",
        rule_name="galaxy-eventhub-demo-consumer",
        parsed_query={},
        deadline=clock.monotonic() + 20,
    )
    # The first two publishes were delivered nowhere; the third was observed.
    assert len(events.put_events_calls) == 3
    # The observed canary was consumed from the probe queue.
    assert sqs.messages.get("galaxy-eventhub-_probe") == []


def test_verify_activation_marker_discrimination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A concurrent registration's canary (different subscriptionId) sits on
    # the probe queue: it is NOT ours — left alone; ours matches and is
    # consumed.
    clock = _wire_activation(monkeypatch)
    sqs = FakeSqs()
    events = FakeEventBridge()
    deps.set_sqs(sqs)
    deps.set_events(events)
    _seed_probe(sqs)
    foreign = {
        "version": "0",
        "id": "foreign-1",
        "detail-type": "galaxy.eventhub.canary.ProbeEvent",
        "source": "urn:galaxy:eventhub-canary",
        "detail": {"canary": True, "subscriptionId": "OTHER-REGISTRATION"},
        "resources": ["canary:OTHER-REGISTRATION"],
        "time": "2026-12-06T10:00:00+00:00",
    }
    sqs.seed_messages(
        "galaxy-eventhub-_probe",
        [sqs.message("foreign", foreign, receipt_handle="rh-foreign")],
    )

    def _sink(bodies: list[dict[str, Any]]) -> None:
        sqs.seed_messages(
            "galaxy-eventhub-_probe",
            [sqs.message(f"canary-{i}", b) for i, b in enumerate(bodies)],
        )

    events.canary_sink = _sink
    events.create_rule(
        name="galaxy-eventhub-demo-consumer",
        event_bus_name="galaxy-events",
        event_pattern="{}",
        targets=[],
    )
    verify_activation(
        subscription_id="sub-1",
        rule_name="galaxy-eventhub-demo-consumer",
        parsed_query={},
        deadline=clock.monotonic() + 20,
    )
    remaining = sqs.messages.get("galaxy-eventhub-_probe") or []
    # The foreign canary was left alone (not deleted); ours was consumed.
    assert [m["ReceiptHandle"] for m in remaining] == ["rh-foreign"]


def test_verify_activation_rule_state_enabled_after_n_polls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Scriptable fake behavior: the rule reports DISABLED for the first two
    # polls, then ENABLED — stage A converges within the budget.
    clock = _wire_activation(monkeypatch)
    sqs = FakeSqs()
    events = FakeEventBridge()
    deps.set_sqs(sqs)
    deps.set_events(events)
    _seed_probe(sqs)
    events.enabled_after_polls = 2
    events.create_rule(
        name="galaxy-eventhub-demo-consumer",
        event_bus_name="galaxy-events",
        event_pattern="{}",
        targets=[],
    )

    def _sink(bodies: list[dict[str, Any]]) -> None:
        sqs.seed_messages(
            "galaxy-eventhub-_probe",
            [sqs.message(f"canary-{i}", b) for i, b in enumerate(bodies)],
        )

    events.canary_sink = _sink
    verify_activation(
        subscription_id="sub-1",
        rule_name="galaxy-eventhub-demo-consumer",
        parsed_query={},
        deadline=clock.monotonic() + 20,
    )
    describes = [c for c in events.rule_calls if c["op"] == "describe_rule"]
    assert len(describes) == 3  # two DISABLED polls + one ENABLED


def test_verify_activation_canary_rejected_fails_fast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CR-1: EventBridge REJECTED the canary entry (FailedEntryCount > 0 —
    e.g. a DetailType over its 128-char limit). The entry is delivered
    nowhere, so stage B must NOT burn the activation window: the same
    TMF-shaped 503 is raised immediately, with zero probe-queue polls."""
    clock = _wire_activation(monkeypatch)
    sqs = ClockSqs(clock)
    events = FakeEventBridge()
    deps.set_sqs(sqs)
    deps.set_events(events)
    _seed_probe(sqs)
    events.put_events_failed_count = 1
    events.canary_delivered = False  # a rejected entry is delivered nowhere
    events.create_rule(
        name="galaxy-eventhub-demo-consumer",
        event_bus_name="galaxy-events",
        event_pattern="{}",
        targets=[],
    )
    start = clock.monotonic()
    with pytest.raises(TmfApiError) as excinfo:
        verify_activation(
            subscription_id="sub-1",
            rule_name="galaxy-eventhub-demo-consumer",
            parsed_query={"eventType": "e" * 200},  # > EventBridge's 128-char bound
            deadline=start + 20,
        )
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "DeliveryActivationTimeout"
    assert excinfo.value.code == "503"
    # Fail fast: no long-poll happened and the clock never moved.
    assert sqs.receive_calls == []
    assert clock.monotonic() == start


def test_verify_activation_canary_entry_error_fails_fast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CR-1 (defense in depth): FailedEntryCount is 0 but an entry carries
    an ErrorCode — still a rejection: fail immediately, never poll."""
    clock = _wire_activation(monkeypatch)
    sqs = ClockSqs(clock)
    events = FakeEventBridge()
    deps.set_sqs(sqs)
    deps.set_events(events)
    _seed_probe(sqs)
    events.put_events_entry_error_codes = ["InvalidEventOptionException"]
    events.canary_delivered = False
    events.create_rule(
        name="galaxy-eventhub-demo-consumer",
        event_bus_name="galaxy-events",
        event_pattern="{}",
        targets=[],
    )
    start = clock.monotonic()
    with pytest.raises(TmfApiError) as excinfo:
        verify_activation(
            subscription_id="sub-1",
            rule_name="galaxy-eventhub-demo-consumer",
            parsed_query={},
            deadline=start + 20,
        )
    assert excinfo.value.reason == "DeliveryActivationTimeout"
    assert sqs.receive_calls == []
    assert clock.monotonic() == start


# --------------------------------------------------------------------------
# verify_delivery_policy (task 3.3 — hub-owned read-back, T-17)
# --------------------------------------------------------------------------


def test_verify_delivery_policy_hub_owned_ok() -> None:
    sqs = FakeSqs()
    deps.set_sqs(sqs)
    sqs.seed_queue(
        "galaxy-eventhub-demo-consumer",
        attributes={
            "Policy": json.dumps(
                {
                    "Version": "2012-10-17",
                    "Statement": [
                        {
                            "Effect": "Allow",
                            "Principal": {"Service": "events.amazonaws.com"},
                            "Action": "sqs:SendMessage",
                            "Resource": "arn:aws:sqs:us-east-2:123456789012:galaxy-eventhub-demo-consumer",
                        }
                    ],
                }
            )
        },
        tags={"owner": "event-hub"},
    )
    verify_delivery_policy(
        queue_name="galaxy-eventhub-demo-consumer", queue_hub_owned=True
    )


def test_verify_delivery_policy_missing_is_503() -> None:
    sqs = FakeSqs()
    deps.set_sqs(sqs)
    sqs.seed_queue("galaxy-eventhub-demo-consumer", tags={"owner": "event-hub"})
    with pytest.raises(TmfApiError) as excinfo:
        verify_delivery_policy(
            queue_name="galaxy-eventhub-demo-consumer", queue_hub_owned=True
        )
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "DeliveryPolicyNotApplied"
    assert excinfo.value.code == "503"


def test_verify_delivery_policy_preprovisioned_not_enforced() -> None:
    # T-17: pre-provisioned queues are not enforced (the hub never mutates
    # them; no get_queue_attributes call happens).
    sqs = FakeSqs()
    deps.set_sqs(sqs)
    sqs.seed_queue("galaxy-eventhub-demo-consumer", tags={"project": "galaxy"})
    verify_delivery_policy(
        queue_name="galaxy-eventhub-demo-consumer", queue_hub_owned=False
    )
    # The queue was not read or mutated (the hub never touches it).
    assert "Policy" not in sqs.queues["galaxy-eventhub-demo-consumer"]["attributes"]


# --------------------------------------------------------------------------
# swap_targets (task 3.4 — add-first ordering)
# --------------------------------------------------------------------------


def test_swap_targets_adds_consumer_then_removes_probe() -> None:
    timeline: list[str] = []
    events = FakeEventBridge(timeline)
    deps.set_events(events)
    events.create_rule(
        name="galaxy-eventhub-demo-consumer",
        event_bus_name="galaxy-events",
        event_pattern="{}",
        targets=[{"Id": "probe", "Arn": "arn:aws:sqs:us-east-2:123456789012:probe"}],
    )
    swap_targets(
        rule_name="galaxy-eventhub-demo-consumer",
        consumer_queue_arn="arn:aws:sqs:us-east-2:123456789012:galaxy-eventhub-demo-consumer",
    )
    # Add-first: there is never a zero-target window (the create_rule mark
    # precedes the swap).
    assert timeline[1:] == [
        "put_targets:galaxy-eventhub-demo-consumer",
        "remove_targets:galaxy-eventhub-demo-consumer",
    ]
    rule = events.rules["galaxy-eventhub-demo-consumer"]
    assert [t["Id"] for t in rule["Targets"]] == ["delivery"]
    assert events.put_targets_calls[0]["targets"][0]["Arn"].endswith(
        "galaxy-eventhub-demo-consumer"
    )
    assert events.remove_targets_calls[0]["ids"] == ["probe"]


def test_swap_targets_failure_raises_for_compensation() -> None:
    # A failure at either step raises → the caller compensates with
    # DeleteRule (which removes both targets).
    events = FakeEventBridge()
    deps.set_events(events)
    events.create_rule(
        name="rule-1",
        event_bus_name="galaxy-events",
        event_pattern="{}",
        targets=[{"Id": "probe", "Arn": "arn:x"}],
    )
    events.remove_targets = _failing_remove_targets  # type: ignore[method-assign]
    with pytest.raises(ClientError):
        swap_targets(rule_name="rule-1", consumer_queue_arn="arn:aws:sqs:x:y:q")


def _failing_remove_targets(**kwargs: Any) -> dict[str, Any]:
    raise ClientError(
        {"Error": {"Code": "InternalError", "Message": "boom"}}, "RemoveTargets"
    )
