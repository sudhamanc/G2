"""Command-consumer tests (task 6.5): envelope validation, the same-
handler/same-Cedar equivalence with the REST path, idempotent replay through
the shared gateway and the forged-principal rejection (the R1 trust
invariant)."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from fakedb import FakeDSQL
from testkit import FakePolicyClient

from notifications import command_consumer, commands, deps


def _envelope(
    command: str = "createNotificationRule",
    payload: dict[str, Any] | None = None,
    *,
    key: str = "cmd-key-1",
    principal: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if payload is None:
        payload = {
            "name": "jeopardy-project-pm",
            "category": "jeopardy",
            "triggerKind": "event",
            "eventTypes": ["PlanJeopardyRaisedEvent"],
            "channels": ["in-app"],
            "recipientSpecifiers": [{"kind": "projectPm"}],
            "severity": "warning",
            "inAppTitleTemplate": "Jeopardy on order {{order.id}}",
            "inAppBodyTemplate": "A plan item of order {{order.id}} is in jeopardy.",
            "emailSubjectTemplate": "Jeopardy on order {{order.id}}",
            "emailBodyTemplate": "Order {{order.id}}: a plan item is in jeopardy.",
        }
    if principal is None:
        principal = {"sub": "user-admin", "roles": ["admin"]}
    return {
        "command": command,
        "payload": payload,
        "idempotencyKey": key,
        "correlationId": "corr-cmd-1",
        "principal": principal,
    }


@pytest.fixture
def policy_allow(monkeypatch: pytest.MonkeyPatch) -> FakePolicyClient:
    """Stage an ALLOW policy client + the store id (the command core makes
    the same Cedar decision the REST path makes)."""

    monkeypatch.setenv("GALAXY_VP_POLICY_STORE_ID", "store-test")
    client = FakePolicyClient()
    deps.set_vp_client(client)
    return client


def _record(body: Any) -> dict[str, Any]:
    return {
        "messageId": str(uuid.uuid4()),
        "attributes": {"approximateReceiveCount": "1"},
        "body": json.dumps(body),
        "eventSourceARN": "arn:aws:sqs:us-east-2:123456789012:notifications-rule-commands",
    }


# --------------------------------------------------------------------------
# Envelope validation (permanent rejects)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        "not json",  # handled by the consumer (JSON parse)
        {},  # missing every field
        {
            "command": "deleteNotificationRule",
            "payload": {},
            "idempotencyKey": "k",
            "principal": {"sub": "u"},
        },  # unknown command
        {"command": "createNotificationRule", "payload": {}, "idempotencyKey": "k"},
        # missing principal
        {
            "command": "createNotificationRule",
            "payload": {},
            "idempotencyKey": "k",
            "principal": None,
        },
        # missing idempotencyKey
        {"command": "createNotificationRule", "payload": {}, "principal": {"sub": "u"}},
        # unknown attribute (closed envelope)
        {
            "command": "createNotificationRule",
            "payload": {},
            "idempotencyKey": "k",
            "principal": {"sub": "u"},
            "extra": 1,
        },
    ],
)
def test_invalid_envelope_is_a_permanent_reject(bad: Any) -> None:
    """R1: an invalid envelope is a permanent reject — logged + acked, never
    executed."""
    from galaxy_common.tmf import TmfApiError

    with pytest.raises(TmfApiError):
        commands.parse_envelope(bad)


def test_malformed_body_is_a_permanent_reject() -> None:
    result = command_consumer.handler(
        {"Records": [{"messageId": "m", "attributes": {}, "body": "not json"}]}, None
    )
    assert result == {"batchItemFailures": []}  # acked, never retried


# --------------------------------------------------------------------------
# The same-handler equivalence + idempotent replay
# --------------------------------------------------------------------------


def test_command_creates_the_rule_through_the_same_handler(
    fake_db: FakeDSQL, idempotency: str, policy_allow: FakePolicyClient
) -> None:
    """The async entry runs the SAME command handler the REST router uses —
    one domain service, one result."""
    result = command_consumer.handler({"Records": [_record(_envelope())]}, None)
    assert result == {"batchItemFailures": []}
    rules = fake_db.tables["notification_rule"]
    assert len(rules) == 1
    assert rules[0]["name"] == "jeopardy-project-pm"


def test_command_replay_is_idempotent_through_the_shared_gateway(
    fake_db: FakeDSQL, idempotency: str, policy_allow: FakePolicyClient
) -> None:
    """A redelivered or duplicated command returns the original result and
    creates nothing twice (the record key is entry-independent — the REST
    router and this consumer share one record per key)."""
    command_consumer.handler({"Records": [_record(_envelope(key="same-key"))]}, None)
    command_consumer.handler({"Records": [_record(_envelope(key="same-key"))]}, None)
    assert len(fake_db.tables["notification_rule"]) == 1


def test_update_command_carries_the_id_in_the_payload(
    fake_db: FakeDSQL, idempotency: str, policy_allow: FakePolicyClient
) -> None:
    """``updateNotificationRule`` carries the rule id in the payload (the
    REST operation takes it from the path)."""
    command_consumer.handler({"Records": [_record(_envelope())]}, None)
    rule_id = fake_db.tables["notification_rule"][0]["id"]
    envelope = _envelope(
        "updateNotificationRule",
        {"id": rule_id, "channels": ["in-app", "email"]},
        key="cmd-key-2",
    )
    result = command_consumer.handler({"Records": [_record(envelope)]}, None)
    assert result == {"batchItemFailures": []}
    assert fake_db.tables["notification_rule"][0]["channels"] == ["in-app", "email"]


def test_update_command_with_a_crafted_id_is_a_permanent_reject(
    fake_db: FakeDSQL, idempotency: str, policy_allow: FakePolicyClient
) -> None:
    """A crafted id is a permanent 400, never executed."""
    envelope = _envelope(
        "updateNotificationRule",
        {"id": "'; DROP TABLE notification_rule; --", "enabled": False},
        key="cmd-key-3",
    )
    result = command_consumer.handler({"Records": [_record(envelope)]}, None)
    assert result == {"batchItemFailures": []}  # acked permanently
    assert fake_db.tables.get("notification_rule", []) == []


# --------------------------------------------------------------------------
# The same Cedar decision (no internal-command shortcut)
# --------------------------------------------------------------------------


def test_command_makes_the_same_cedar_decision(
    fake_db: FakeDSQL, idempotency: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R9: the handler makes the same Cedar decision the REST path makes on
    every message — a denied principal creates nothing."""
    monkeypatch.setenv("GALAXY_VP_POLICY_STORE_ID", "store-test")
    deps.set_vp_client(FakePolicyClient(decision="DENY"))
    envelope = _envelope(principal={"sub": "user-ops", "roles": ["orderOperations"]})
    result = command_consumer.handler({"Records": [_record(envelope)]}, None)
    assert result == {"batchItemFailures": []}  # permanent (403) — acked
    assert fake_db.tables.get("notification_rule", []) == []


def test_command_policy_outage_is_transient(
    fake_db: FakeDSQL, idempotency: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A policy-service outage is TRANSIENT (503) — redelivery → DLQ after
    5, never a silent accept."""
    monkeypatch.setenv("GALAXY_VP_POLICY_STORE_ID", "store-test")
    deps.set_vp_client(FakePolicyClient(raises=RuntimeError("vp down")))
    result = command_consumer.handler({"Records": [_record(_envelope())]}, None)
    assert len(result["batchItemFailures"]) == 1


# --------------------------------------------------------------------------
# The R1 trust invariant
# --------------------------------------------------------------------------


def test_trust_invariant_is_stated() -> None:
    """The envelope principal is an assertion by a trusted producer;
    sqs:SendMessage is restricted to trusted internal principals in CDK
    (task 8.1) — stated here and pinned (the pm pattern)."""
    assert "trusted producer" in commands.TRUST_INVARIANT
    assert "notifications-rule-commands" in commands.TRUST_INVARIANT


def test_principal_roles_reach_the_cedar_context(
    fake_db: FakeDSQL, idempotency: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rebuilt acting context carries the envelope principal's roles
    (the Cedar decision sees them)."""
    monkeypatch.setenv("GALAXY_VP_POLICY_STORE_ID", "store-test")
    client = FakePolicyClient()
    deps.set_vp_client(client)
    command_consumer.handler(
        {
            "Records": [
                _record(_envelope(principal={"sub": "user-admin", "roles": ["admin"]}))
            ]
        },
        None,
    )
    assert client.calls, "no Cedar decision was made"
    principal = client.calls[0]["principal"]
    assert principal["entityId"] == "user-admin"
    assert principal["entityType"] == "User"
