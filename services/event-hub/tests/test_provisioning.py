"""Unit tests for the provisioning/retirement domain (task 3.4).

Covers the task verify clauses: rule-pattern derivation for every query key
and the empty query; retirement ordering and its retry-convergence;
ownership-tag-gated deletion; and the compensation path (exercised through
``subscriptions.register_listener`` in test_subscriptions — the row → retired
transition and the unconsumed idempotency key).
"""

from __future__ import annotations

import json

import pytest
from botocore.exceptions import ClientError
from conftest import FakeEventBridge, FakeSqs
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from event_hub import deps
from event_hub.provisioning import (
    delete_hub_queues,
    derive_rule_pattern,
    disable_delivery_rule,
    ensure_rule,
    provision_subscription,
    validate_callback,
    validate_query,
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
    )
    # A retry (same registration, same derived pattern) converges: the
    # ConflictException is describe-and-verified, then treated as success.
    ensure_rule(
        events,
        name="rule-1",
        bus_name="galaxy-events",
        pattern=pattern,
        target_arn="arn:aws:sqs:us-east-2:123456789012:q",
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
    )
    with pytest.raises(RuntimeError):
        ensure_rule(
            events,
            name="rule-1",
            bus_name="galaxy-events",
            pattern={"source": ["urn:galaxy:demo"]},
            target_arn="arn:aws:sqs:us-east-2:123456789012:q",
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


def test_disable_delivery_rule_calls_disable_rule() -> None:
    events = FakeEventBridge()
    deps.set_events(events)
    disable_delivery_rule(rule_name="galaxy-eventhub-rule-sub-1")
    assert events.disabled == ["galaxy-eventhub-rule-sub-1"]


def test_disable_and_describe_target_the_custom_bus() -> None:
    """test-eh-3: disable_rule and describe_rule must carry the custom bus
    name — without EventBusName EventBridge searches the DEFAULT bus and
    raises ResourceNotFoundException (every unregister 500'd, and the
    RuleAlreadyExists retry path broke)."""
    events = FakeEventBridge()
    deps.set_events(events)

    disable_delivery_rule(rule_name="galaxy-eventhub-demo-consumer")
    disable_call = next(c for c in events.rule_calls if c["op"] == "disable_rule")
    assert disable_call["event_bus_name"] == "galaxy-events"

    # The RuleAlreadyExists retry path describes on the custom bus too.
    pattern = {"source": [{"prefix": "urn:galaxy:"}]}
    ensure_rule(
        events,
        name="galaxy-eventhub-demo-consumer",
        bus_name="galaxy-events",
        pattern=pattern,
        target_arn="arn:aws:sqs:us-east-2:123456789012:q",
    )
    ensure_rule(  # second call → ConflictException → describe-and-verify
        events,
        name="galaxy-eventhub-demo-consumer",
        bus_name="galaxy-events",
        pattern=pattern,
        target_arn="arn:aws:sqs:us-east-2:123456789012:q",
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
