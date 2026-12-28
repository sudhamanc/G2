"""Orchestration security tests (task 8.3 of add-orchestration).

The threat-model remediations (``factory/threat-model.md``, final PASS) carried
as automated legs, exercised through the **real** router and handlers (the
``orchestration_wsgi`` contract harness) and the real coordinator / durable
plan-item code — not just at the unit level:

* **(a) TM-ORCH-01 — real-Cedar verification (the m-0015 lesson).** The policy
  decisions are made by :class:`DeployedCedarSemantics`, a faithful stand-in
  for the **deployed** Cedar policy set (``infra/lib/identity-stack.ts``
  ``orchestrationCommandAccess`` / ``orchestrationReadAccess`` +
  ``adminFullAccess``). An order-operations caller is accepted on commands AND
  reads; a **customerProjectManager-role caller is denied 403 with NO data on
  every read** (plan collection, plan by id, job, fallout task, order status)
  **and** on commands; a policy-service outage fails closed 503 on both gates.
  A **real-Cedar-engine** verification of the same policy text (``cedarpy``,
  the Rust Cedar engine) runs when available (``uv run --with cedarpy pytest
  tests/security``) — and a drift guard proves the mirrored policy text still
  matches the stacks.
* **(b) TM-ORCH-04/06 — envelope validation.** A message with the wrong
  ``source`` for its registration, an unknown ``type`` or a malformed envelope
  is **permanently rejected** (logged + acked, never executed, never retried —
  no batch-item failure, no DLQ loop), and a **spoofed event payload drives no
  transition** (the coordinator re-reads state from DSQL; the event is a
  trigger, not a data source).
* **(c) TM-ORCH-02 — control-callback validation.** The pinned rule table:
  cancel/compensate/amend landing at/past PONR or terminal is a **no-op +
  audit, never a state change**; retry outside ``wait-for-operator`` is
  rejected; an unknown command is rejected, never guessed. The durable leg
  proves an invalid control command is a no-op and the item keeps waiting.
* **(d) TM-ORCH-06 — redaction.** A sentinel secret in a hub-returned external
  ref or a callback result payload trips ``assert_no_secrets`` **before** the
  item row is updated / the payload is logged — the secret reaches neither the
  item row, the logs, nor the outbox.
* **(e) TM-ORCH-05 + m-0919/m-1119 — named-Client report grants + queue
  policy.** The report grants are pinned as **named-Client** permits
  (``Client::<orchestration m2m client id>``, never a blanket ``principal is
  Client`` — another component's M2M client cannot inherit the report path),
  and the delivery-queue producer-trust invariant (``SendMessage`` only from
  EventBridge over TLS + an explicit non-TLS Deny) is pinned at the source.
* **(f) TM-ORCH-08/09 — injection + mass assignment.** Hostile filter /
  ``fields=`` / paging / ``{id}`` values are bound parameters or rejected —
  never interpolated into SQL text; every command body is closed
  (``additionalProperties: false``), a mass-assignment key is a TMF 400 naming
  the key, and nothing is stored.

Run (from the repository root)::

    uv run pytest tests/security/test_orchestration_security.py -q

The real-Cedar-engine policy verification additionally runs with::

    uv run --with cedarpy pytest tests/security/test_orchestration_security.py -q
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]

# Make the contract harness (and the service it drives) importable. The
# harness installs the caller injection and the fakes at import.
sys.path.insert(0, str(ROOT / "tests" / "contract"))

# The harness import MUST come first: it inserts the service source path and
# sets the env the handlers read at import (its module docstring) — so the
# block is deliberately NOT isort-ordered (I001 suppressed).
from orchestration_wsgi import (  # noqa: I001
    ITEM_B_ID,
    ITEM_ID,
    PLAN_ID,
    PM_CALLER,
    PRODUCT_ORDER_ID,
    SERVICE_ORDER_ID,
    TASK_ID,
    call,
    caller_injection,
    dedupe,
    dsql,
    idempotency_table_env,
    reset_harness,
    seed_fallout_state,
    set_caller,
    set_policy,
)
from galaxy_common.policy import IsAuthorizedResult
from orchestration import coordinator, deps, domain

#: The orchestration M2M client id the named-Client report grants (TM-ORCH-05)
#: and the publish binding pin — ``principal == Client::<id>``. The deploy-time
#: id is a ComponentIdentities token; this is the test's stand-in (it matches
#: the ComponentIdentities registry's ``galaxy-dev-orchestration-m2m``).
ORCH_M2M_CLIENT_ID = "client-orchestration-m2m"

#: The sentinel secret: it must never appear in an item row, a log record, an
#: outbox row or a response body on any redaction path (TM-ORCH-06).
SENTINEL_SECRET = "SENTINEL-SECRET-DO-NOT-LEAK-9f86d081884c7d65"

BASE = "/tmf-api/processFlowManagement/v4"
PROCESS_FLOWS = f"{BASE}/processFlow"
JOBS = f"{BASE}/job"
FALLOUT_TASKS = f"{BASE}/falloutTask"
TRIGGER = f"{BASE}/planBuildingTrigger"
ORDER_STATUS = f"{BASE}/orderStatus"


def _flow(plan_id: str = PLAN_ID) -> str:
    return f"{PROCESS_FLOWS}/{plan_id}"


def _job(item_id: str) -> str:
    return f"{JOBS}/{item_id}"


def _task(task_id: str = TASK_ID) -> str:
    return f"{FALLOUT_TASKS}/{task_id}"


def _clear_idempotency_table() -> None:
    """Empty the moto-backed idempotency table between tests."""
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    table = os.environ["IDEMPOTENCY_TABLE_NAME"]
    desc = client.describe_table(TableName=table)["Table"]
    key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
    start_key: dict | None = None
    while True:
        resp = client.scan(
            TableName=table, **({"ExclusiveStartKey": start_key} if start_key else {})
        )
        for item in resp.get("Items", []):
            client.delete_item(TableName=table, Key={a: item[a] for a in key_attrs})
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> Any:
    """A moto-backed DynamoDB idempotency table for the whole module (shared
    with the contract module — the ``IdempotencyGateway`` caches its
    persistence layer and the table name on first use)."""
    import boto3
    from moto import mock_aws

    with idempotency_table_env(), mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName="galaxy-idempotency-orch-contract",
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield


@pytest.fixture(autouse=True)
def _isolate() -> Any:
    """Fresh seeded DSQL + an empty idempotency table + the orchestration
    caller injection for every test (the m-0200 lesson — another component's
    harness may own the process-wide ``authenticate`` in a full-suite run)."""
    reset_harness()
    _clear_idempotency_table()
    with caller_injection():
        yield


# ===========================================================================
# A faithful stand-in for the DEPLOYED Cedar policy set (TM-ORCH-01)
# ===========================================================================


class DeployedCedarSemantics:
    """A policy client that evaluates the **deployed** Cedar policy semantics.

    Mirrors the policy statements in ``infra/lib/identity-stack.ts``
    (``orchestrationCommandAccess``, ``orchestrationReadAccess``) plus the
    identity stack's ``adminFullAccess``. Unlike the service's permissive unit
    fake (which lets any caller through), this pins the role-keyed grants, so
    it catches a TM-ORCH-01 regression (a PM reading plans). It is the
    build-stage stand-in for the real engine; the ``cedarpy``-based test below
    verifies the same policy text with the actual Rust Cedar engine when
    available.
    """

    def __init__(self) -> None:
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
                "context": context,
                "entities": entities,
            }
        )
        kind = str(principal.get("entityType"))
        action_id = str(action.get("actionId"))
        roles = self._roles(entities)

        # adminFullAccess (identity stack): an admin User permits everything.
        # `principal is User` — it NEVER covers a Client (M2M) principal.
        if kind == "User" and "admin" in roles:
            return IsAuthorizedResult(decision="ALLOW")

        # Both orchestration actions are User principals only: the M2M client
        # publishes events and submits reports; it never calls the TMF701 API.
        if kind != "User":
            return IsAuthorizedResult(decision="IMPLICIT_DENY")

        if action_id == "orchestrationCommand":
            # orderOperations only (admin rides the blanket above).
            if "orderOperations" in roles:
                return IsAuthorizedResult(decision="ALLOW")
            return IsAuthorizedResult(decision="IMPLICIT_DENY")

        if action_id == "viewOrchestrationData":
            # orderOperations + integrationEngineer (admin rides the blanket).
            # customerProjectManager is DELIBERATELY ABSENT (TM-ORCH-01).
            if roles & {"orderOperations", "integrationEngineer"}:
                return IsAuthorizedResult(decision="ALLOW")
            return IsAuthorizedResult(decision="IMPLICIT_DENY")

        return IsAuthorizedResult(decision="IMPLICIT_DENY")

    @staticmethod
    def _roles(entities: list[dict[str, Any]] | None) -> set[str]:
        if not entities:
            return set()
        attributes = entities[0].get("attributes") or {}
        roles = attributes.get("roles") or {}
        return {
            str(entry.get("string"))
            for entry in roles.get("set", [])
            if isinstance(entry, dict)
        }


@pytest.fixture
def deployed_cedar() -> DeployedCedarSemantics:
    """Wire the faithful deployed-policy client into the handler's seam."""
    client = DeployedCedarSemantics()
    deps.set_vp_client(client)
    return client


# ---------------------------------------------------------------------------
# (a) TM-ORCH-01 — real-Cedar verification through the real router
# ---------------------------------------------------------------------------


def test_a_order_operations_accepted_on_commands_and_reads(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """An order-operations caller is accepted on commands AND reads (the Cedar
    grant covers both actions)."""
    from orchestration_wsgi import ORDER_OPERATIONS_CALLER

    set_caller(ORDER_OPERATIONS_CALLER)
    # Seed a consistent fallout state so the fallout-task read has a row.
    seed_fallout_state(dsql())
    # Reads.
    for path in (PROCESS_FLOWS, _flow(), _job(ITEM_ID), FALLOUT_TASKS, _task()):
        result = call("GET", path)
        assert result.status == 200, f"{path}: {result.body}"
    # A command.
    result = call("POST", f"{_flow()}/hold", headers={"Idempotency-Key": "k-hold"})
    assert result.status == 200, result.body
    # The Cedar gate ran with the right actions.
    actions = {str(c["action"].get("actionId")) for c in deployed_cedar.calls}
    assert "viewOrchestrationData" in actions
    assert "orchestrationCommand" in actions


def test_a_customer_pm_is_forbidden_on_every_read_with_no_data(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """Scenario: Caller without read authorization cannot read (TM-ORCH-01):
    a customerProjectManager-role caller gets 403 with NO plan, item, projection
    or fallout data on every read — plan collection, plan by id, job, fallout
    task, order status."""
    set_caller(PM_CALLER)
    for path in (
        PROCESS_FLOWS,
        _flow(),
        f"{_flow()}/job",
        JOBS,
        _job(ITEM_ID),
        FALLOUT_TASKS,
        _task(),
        f"{ORDER_STATUS}/{PRODUCT_ORDER_ID}",
    ):
        result = call("GET", path)
        assert result.status == 403, f"{path}: {result.body}"
        assert isinstance(result.body, dict)
        assert result.body.get("code") and result.body.get("reason")
        # No data is returned: never a list, never a resource body.
        assert not isinstance(result.body, list)
        assert "@type" not in result.body
        assert "job" not in result.body
    # The gate ran with the read action (and denied).
    assert any(
        str(c["action"].get("actionId")) == "viewOrchestrationData"
        for c in deployed_cedar.calls
    )


def test_a_customer_pm_is_forbidden_on_commands(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """Scenario: Caller without orchestration authorization is forbidden: a
    customerProjectManager-role caller submitting a valid command gets 403 and
    the plan is unchanged."""
    set_caller(PM_CALLER)
    before = len(dsql().tables.get("orchestration_plan", []))
    result = call(
        "POST",
        f"{_flow()}/amendment",
        headers={"Idempotency-Key": "k-pm-amend"},
        json_body={"revisionRef": "rev-2"},
    )
    assert result.status == 403, result.body
    assert len(dsql().tables.get("orchestration_plan", [])) == before
    assert any(
        str(c["action"].get("actionId")) == "orchestrationCommand"
        for c in deployed_cedar.calls
    )


def test_a_policy_unavailable_fails_closed_503_on_both_gates() -> None:
    """TM-ORCH-01 fail closed: a policy-service outage is a TMF 503 on reads
    AND commands — access is never granted without an explicit allow."""
    set_policy(raises=RuntimeError("policy service unavailable"))
    read = call("GET", PROCESS_FLOWS)
    assert read.status == 503, read.body
    assert read.body["reason"] == "PolicyServiceUnavailable"
    command = call("POST", f"{_flow()}/hold", headers={"Idempotency-Key": "k-503"})
    assert command.status == 503, command.body
    assert command.body["reason"] == "PolicyServiceUnavailable"


# ---------------------------------------------------------------------------
# (b) TM-ORCH-04/06 — envelope validation at the coordinator
# ---------------------------------------------------------------------------

BASE_DETAIL = {
    "specversion": "1.0",
    "datacontenttype": "application/json",
    "correlationid": "corr-sec",
}


#: The component → consumer_id mapping (inverts the coordinator's
#: ``_CONSUMER_COMPONENTS`` — the source of truth, so this cannot drift). The
#: hub derives the delivery-queue name from the consumer_id
#: (``galaxy-eventhub-<consumerId>``), so the SQS ``eventSourceARN`` the
#: coordinator reads (``_queue_component``) carries the consumer_id as its
#: suffix (design › Integration Q6 / the m-1253 decision: three delivery
#: queues, one registration each).
_COMPONENT_CONSUMER: dict[str, str] = {
    component: consumer_id
    for consumer_id, component in coordinator._CONSUMER_COMPONENTS.items()
}


def _record(detail: Any, *, message_id: str | None = None) -> dict[str, Any]:
    """Wrap an EventBridge ``detail`` in the SQS record shape (or a raw body).

    The ``eventSourceARN`` names the hub delivery queue the event arrives on —
    derived from the detail's TYPE (the event arrives on the queue registered
    for its type's source component, Q6 / m-1253). Without it the coordinator's
    ``_queue_component`` fails closed (unknown queue) and the named envelope
    scenarios (wrong-source permanent reject, spoofed payload → DSQL re-read)
    would never be exercised — they would all pass via the fail-closed path."""
    if isinstance(detail, str):
        body = detail
        # A raw (non-JSON) body fails the JSON parse before the queue check, so
        # the ARN is unused; name a known queue for shape fidelity.
        consumer_id = "orchestration-so"
    else:
        body = json.dumps({"detail": detail})
        event_type = detail.get("type", "")
        source = coordinator.KNOWN_EVENT_SOURCES.get(event_type, "")
        consumer_id = _COMPONENT_CONSUMER.get(source, "orchestration-so")
    arn = f"arn:aws:sqs:us-east-2:123456789012:galaxy-eventhub-{consumer_id}"
    return {
        "messageId": message_id or str(uuid.uuid4()),
        "body": body,
        "attributes": {"approximateReceiveCount": "1"},
        "eventSourceARN": arn,
    }


def _envelope(
    *, event_type: str, source: str, subject: str, **data_event: Any
) -> dict[str, Any]:
    event_id = str(uuid.uuid4())
    detail = dict(BASE_DETAIL)
    detail.update(
        {
            "id": event_id,
            "source": source,
            "type": event_type,
            "subject": subject,
            "orderid": PRODUCT_ORDER_ID,
            "data": {
                "eventId": event_id,
                "eventType": event_type.rsplit(".", 1)[-1],
                "event": data_event,
            },
        }
    )
    return detail


def _run_coordinator(detail: Any) -> dict[str, Any]:
    return coordinator.handler({"Records": [_record(detail)]}, None)


def test_b_wrong_source_for_registration_is_permanent_reject() -> None:
    """TM-ORCH-04: a message whose ``source`` does not match the expected
    component for its type is permanently rejected — logged + acked (no batch
    item failure, never retried), never executed, no state touched."""
    before = len(dsql().tables.get("orchestration_plan", []))
    # A service-order creation event claiming the orchestration source.
    detail = _envelope(
        event_type="galaxy.service-ordering.ServiceOrderCreateEvent",
        source="urn:galaxy:orchestration",  # wrong for this type
        subject=SERVICE_ORDER_ID,
    )
    record = _record(detail)
    # Sensitivity: the record names a KNOWN queue (the type's source component's
    # delivery queue — orchestration-so), so the coordinator recognises the
    # registration and rejects on the SOURCE mismatch — not the fail-closed
    # unknown-queue path (which a missing eventSourceARN would take).
    assert coordinator._queue_component(record) == "urn:galaxy:service-ordering"
    result = coordinator.handler({"Records": [record]}, None)
    assert result == {"batchItemFailures": []}  # acked, not retried
    assert len(dsql().tables.get("orchestration_plan", [])) == before


def test_b_unknown_type_is_permanent_reject() -> None:
    """TM-ORCH-04: an unknown ``type`` is permanently rejected (acked, never
    executed, never retried)."""
    detail = _envelope(
        event_type="galaxy.mystery.WhateverEvent",
        source="urn:galaxy:service-ordering",
        subject=SERVICE_ORDER_ID,
    )
    result = _run_coordinator(detail)
    assert result == {"batchItemFailures": []}


def test_b_malformed_envelope_is_permanent_reject() -> None:
    """TM-ORCH-04: a malformed envelope (not JSON / no detail) is permanently
    rejected (acked, never retried)."""
    result = coordinator.handler(
        {"Records": [_record("not-json", message_id="m-bad")]}, None
    )
    assert result == {"batchItemFailures": []}
    result = _run_coordinator({"type": "x"})  # no data payload
    assert result == {"batchItemFailures": []}


def test_b_spoofed_event_payload_drives_no_transition() -> None:
    """TM-ORCH-06: a spoofed event payload drives no transition — the event is
    a trigger, not a data source. A forged "completed" item event for an item
    that is NOT completed in DSQL changes nothing (the coordinator re-reads
    state from DSQL)."""
    # The seeded item B is "waiting" in DSQL. Forge a completion event for it.
    spoofed = _envelope(
        event_type="galaxy.orchestration.PlanItemStateChangeEvent",
        source="urn:galaxy:orchestration",
        subject=ITEM_B_ID,
        planItem={"id": ITEM_B_ID, "planId": PLAN_ID, "state": "completed"},
    )
    _run_coordinator(spoofed)
    # Sensitivity: the event passed envelope validation (it arrived on the queue
    # its type's source registers — orchestration-self) and reached the dedupe
    # claim + the DSQL re-read, NOT the fail-closed unknown-queue path (which
    # rejects before the claim is made). The claim proves the named path ran.
    assert f"{coordinator.CONSUMER_ID}#{spoofed['data']['eventId']}" in dedupe().items
    item_b = next(
        row
        for row in dsql().tables["orchestration_plan_item"]
        if row["id"] == ITEM_B_ID
    )
    # The item is unchanged — the spoofed payload drove no transition.
    assert item_b["state"] == "waiting"


# ---------------------------------------------------------------------------
# (c) TM-ORCH-02 — control-callback validation rule table
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("command", "phase", "ponr", "terminal", "expected_accept", "expected_reason"),
    [
        # cancel/compensate/amend are PONR-governed: rejected at/past PONR.
        (
            "cancel",
            domain.WAIT_FOR_COMPLETION,
            "at",
            False,
            False,
            domain.REASON_AT_PONR,
        ),
        (
            "cancel",
            domain.WAIT_FOR_COMPLETION,
            "past",
            False,
            False,
            domain.REASON_PAST_PONR,
        ),
        (
            "amend",
            domain.WAIT_FOR_COMPLETION,
            "at",
            False,
            False,
            domain.REASON_AT_PONR,
        ),
        (
            "amend",
            domain.WAIT_FOR_COMPLETION,
            "past",
            False,
            False,
            domain.REASON_PAST_PONR,
        ),
        # ... and rejected in a terminal state (the check order is terminal →
        # PONR → phase, so a terminal item reports "terminal" first).
        (
            "cancel",
            domain.WAIT_FOR_COMPLETION,
            "pre",
            True,
            False,
            domain.REASON_TERMINAL,
        ),
        (
            "amend",
            domain.WAIT_FOR_COMPLETION,
            "pre",
            True,
            False,
            domain.REASON_TERMINAL,
        ),
        # amend is only accepted in pre-PONR wait-for-completion.
        (
            "amend",
            domain.WAIT_FOR_OPERATOR,
            "pre",
            False,
            False,
            domain.REASON_PHASE_NOT_ELIGIBLE,
        ),
        # retry is only accepted in wait-for-operator (PONR-independent).
        (
            "retry",
            domain.WAIT_FOR_COMPLETION,
            "pre",
            False,
            False,
            domain.REASON_PHASE_NOT_ELIGIBLE,
        ),
        ("retry", domain.WAIT_FOR_OPERATOR, "past", False, True, None),
        # An unknown command is rejected, never guessed.
        (
            "teleport",
            domain.WAIT_FOR_COMPLETION,
            "pre",
            False,
            False,
            domain.REASON_UNKNOWN_COMMAND,
        ),
        # The accepted windows.
        ("cancel", domain.WAIT_FOR_COMPLETION, "pre", False, True, None),
        ("cancel", domain.WAIT_FOR_OPERATOR, "pre", False, True, None),
        ("amend", domain.WAIT_FOR_COMPLETION, "pre", False, True, None),
        ("retry", domain.WAIT_FOR_OPERATOR, "pre", False, True, None),
        ("skip", domain.WAIT_FOR_OPERATOR, "pre", False, True, None),
    ],
)
def test_c_control_rule_table(
    command: str,
    phase: str,
    ponr: domain.PonrPosition,
    terminal: bool,
    expected_accept: bool,
    expected_reason: str | None,
) -> None:
    """TM-ORCH-02: the pinned control-callback validation rule table — every
    accept window and every reject condition (cancel/amend landing at/past PONR
    or terminal, retry outside wait-for-operator, unknown command)."""
    decision = domain.validate_control(command, phase, ponr, terminal)
    assert decision.accepted is expected_accept
    if expected_reason is not None:
        assert decision.reason == expected_reason


def test_c_invalid_control_command_is_noop_and_item_keeps_waiting() -> None:
    """TM-ORCH-02 durable leg: a ``cancel`` landing at PONR is a no-op + audit
    (no state change); the execution re-enters the wait with a fresh callback id
    and the item keeps waiting. (The durable runner is exercised here through
    the real item_execution handler.)"""
    from aws_durable_execution_sdk_python_testing import DurableFunctionTestRunner
    from orchestration import item_execution

    conn = dsql()
    # A one-step PONR-flagged pattern on a running item.
    from orchestration_wsgi import catalog as _catalog
    from orchestration_wsgi import resolved_pattern as _resolved_pattern
    from orchestration_wsgi import service_order as _service_order
    from orchestration_wsgi import service_order_item as _soi
    from orchestration_wsgi import upstream as _upstream

    step = {
        "id": "design-connectivity",
        "kind": "callSystem",
        "system": "oso",
        "operation": "createDesign",
        "completionMode": "callback",
        "dependsOn": [],
        "retryPolicy": {
            "maxAttempts": 3,
            "initialInterval": "PT30S",
            "backoffCoefficient": 2.0,
            "maxInterval": "PT15M",
        },
        "timeout": "P10D",
        "pollInterval": "PT1M",
        "ponr": True,  # the current step IS the PONR-flagged step
        "jeopardyAfter": "P7D",
    }
    _catalog().patterns["7f1c2d3e-0000-4000-8000-000000000001"] = _resolved_pattern(
        steps=[step]
    )
    _catalog().spec_refs["5a1c2d3e-0000-4000-8000-000000000001"] = (
        "7f1c2d3e-0000-4000-8000-000000000001"
    )
    _upstream().orders[SERVICE_ORDER_ID] = _service_order(
        items=[_soi(sites=["site-a"])]
    )
    # Re-seed the item as the PONR-flagged step in flight (running).
    conn.tables["orchestration_plan_item"] = []
    conn.seed(
        "orchestration_plan_item",
        [
            {
                "id": ITEM_ID,
                "plan_id": PLAN_ID,
                "service_order_id": SERVICE_ORDER_ID,
                "product_order_id": PRODUCT_ORDER_ID,
                "service_order_item_id": "soi-1",
                "pattern_id": "7f1c2d3e-0000-4000-8000-000000000001",
                "pattern_version": 1,
                "step_id": "design-connectivity",
                "step_name": None,
                "site_id": "site-a",
                "input_fingerprint": None,
                "depends_on": [],
                "state": "running",
                "ponr": True,
                "past_ponr": False,
                "attempt": 1,
                "execution_generation": 1,
                "started_execution_generation": 1,
                "started_attempt": 1,
                "execution_arn": None,
                "execution_name": f"{ITEM_ID}-g1-a1",
                "callback_id": None,
                "external_refs": {},
                "jeopardy": False,
                "jeopardy_raised_at": None,
                "due_date": None,
                "resume_state": None,
                "last_error": None,
                "state_changed_at": "2026-12-11T08:00:00+00:00",
                "created_at": "2026-12-11T08:00:00+00:00",
                "updated_at": "2026-12-11T08:00:00+00:00",
            }
        ],
    )
    # A hub that accepts the invoke (callback mode → the execution waits).
    from orchestration_wsgi import _FakeHubClient

    class _QueueHub(_FakeHubClient):
        def invoke(self, **kwargs: Any) -> Any:
            from orchestration.hub_client import HubInvokeResult

            self.invokes.append(kwargs)
            return HubInvokeResult(
                status="accepted", external_ref="ext-1", data=None, error=None
            )

    deps.set_hub_client(_QueueHub())

    payload = json.dumps(
        {"planItemId": ITEM_ID, "executionGeneration": 1, "attempt": 1}
    )
    runner = DurableFunctionTestRunner(
        handler=item_execution.handler, poll_interval=0.01, skip_time=True
    )
    with runner:
        arn = runner.run_async(input=payload, execution_timeout=15)
        callback_id = runner.wait_for_callback(
            arn, name="wait-for-completion", timeout=10
        )
        # An invalid control command (cancel at PONR) — no-op + audit.
        runner.send_callback_success(
            callback_id,
            result=json.dumps({"kind": "control", "command": "cancel"}).encode(),
        )
        # The execution re-enters the wait with a fresh callback id.
        callback_id2 = runner.wait_for_callback(
            arn, name="wait-for-completion-2", timeout=10
        )
        item_mid = next(
            row
            for row in conn.tables["orchestration_plan_item"]
            if row["id"] == ITEM_ID
        )
        assert item_mid["state"] in {"running", "waiting"}  # not cancelled
        # A valid result now completes it.
        runner.send_callback_success(
            callback_id2,
            result=json.dumps(
                {
                    "kind": "result",
                    "externalRef": "ext-1",
                    "confirmationId": "c1",
                    "data": {},
                    "error": None,
                }
            ).encode(),
        )
        result = runner.wait_for_result(arn, timeout=10)
        assert result.status.name == "SUCCEEDED"
    item = next(
        row for row in conn.tables["orchestration_plan_item"] if row["id"] == ITEM_ID
    )
    assert item["state"] == "completed"


# ---------------------------------------------------------------------------
# (d) TM-ORCH-06 — redaction
# ---------------------------------------------------------------------------


def test_d_sentinel_in_external_ref_never_persisted_or_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """TM-ORCH-06: a secret-shaped value in the hub's returned external ref
    trips ``assert_no_secrets`` **before** the item row is updated — the step
    fails (the secret is never checkpointed), the external ref is never
    persisted, and the secret appears in no log record."""
    import contextlib

    from aws_durable_execution_sdk_python_testing import DurableFunctionTestRunner
    from orchestration import item_execution
    from orchestration_wsgi import catalog as _catalog
    from orchestration_wsgi import resolved_pattern as _resolved_pattern
    from orchestration_wsgi import service_order as _service_order
    from orchestration_wsgi import service_order_item as _soi
    from orchestration_wsgi import upstream as _upstream

    conn = dsql()
    step = {
        "id": "design-connectivity",
        "kind": "callSystem",
        "system": "oso",
        "operation": "createDesign",
        "completionMode": "sync",  # sync → the invoke result is the completion
        "dependsOn": [],
        "retryPolicy": {
            "maxAttempts": 3,
            "initialInterval": "PT30S",
            "backoffCoefficient": 2.0,
            "maxInterval": "PT15M",
        },
        "timeout": "P10D",
        "ponr": False,
    }
    _catalog().patterns["7f1c2d3e-0000-4000-8000-000000000001"] = _resolved_pattern(
        steps=[step]
    )
    _catalog().spec_refs["5a1c2d3e-0000-4000-8000-000000000001"] = (
        "7f1c2d3e-0000-4000-8000-000000000001"
    )
    _upstream().orders[SERVICE_ORDER_ID] = _service_order(
        items=[_soi(sites=["site-a"])]
    )
    conn.tables["orchestration_plan_item"] = []
    conn.seed(
        "orchestration_plan_item",
        [
            {
                "id": ITEM_ID,
                "plan_id": PLAN_ID,
                "service_order_id": SERVICE_ORDER_ID,
                "product_order_id": PRODUCT_ORDER_ID,
                "service_order_item_id": "soi-1",
                "pattern_id": "7f1c2d3e-0000-4000-8000-000000000001",
                "pattern_version": 1,
                "step_id": "design-connectivity",
                "step_name": None,
                "site_id": "site-a",
                "input_fingerprint": None,
                "depends_on": [],
                "state": "running",
                "ponr": False,
                "past_ponr": False,
                "attempt": 1,
                "execution_generation": 1,
                "started_execution_generation": 1,
                "started_attempt": 1,
                "execution_arn": None,
                "execution_name": f"{ITEM_ID}-g1-a1",
                "callback_id": None,
                "external_refs": {},
                "jeopardy": False,
                "jeopardy_raised_at": None,
                "due_date": None,
                "resume_state": None,
                "last_error": None,
                "state_changed_at": "2026-12-11T08:00:00+00:00",
                "created_at": "2026-12-11T08:00:00+00:00",
                "updated_at": "2026-12-11T08:00:00+00:00",
            }
        ],
    )

    # A hub whose invoke returns a secret-shaped external ref.
    from orchestration.hub_client import HubInvokeResult
    from orchestration_wsgi import _FakeHubClient

    class _SecretHub(_FakeHubClient):
        def invoke(self, **kwargs: Any) -> Any:
            self.invokes.append(kwargs)
            return HubInvokeResult(
                status="completed",
                external_ref=f"api_key={SENTINEL_SECRET}",
                data=None,
                error=None,
            )

    deps.set_hub_client(_SecretHub())

    payload = json.dumps(
        {"planItemId": ITEM_ID, "executionGeneration": 1, "attempt": 1}
    )
    runner = DurableFunctionTestRunner(
        handler=item_execution.handler, poll_interval=0.01, skip_time=True
    )
    with runner, contextlib.suppress(Exception):
        arn = runner.run_async(input=payload, execution_timeout=4)
        runner.wait_for_result(arn, timeout=4)

    item = next(
        row for row in conn.tables["orchestration_plan_item"] if row["id"] == ITEM_ID
    )
    # The secret-shaped ref was NOT persisted.
    assert SENTINEL_SECRET not in json.dumps(item.get("external_refs", {}))
    # The item was NOT completed (the step failed before complete-item).
    assert item["state"] != "completed"
    # The secret appears in no log record.
    assert SENTINEL_SECRET not in caplog.text
    # And it reached no outbox row.
    for row in conn.tables.get("orchestration_outbox", []):
        assert SENTINEL_SECRET not in json.dumps(row.get("payload", {}))


# ---------------------------------------------------------------------------
# (e) TM-ORCH-05 + m-0919/m-1119 — named-Client report grants + queue policy
# ---------------------------------------------------------------------------


def test_e_report_grants_are_named_client_never_blanket() -> None:
    """TM-ORCH-05: the report grants (manageServiceOrder/manageProductOrder)
    are pinned as **named-Client** permits bound to the orchestration M2M
    client id — NEVER a blanket ``principal is Client``. Another component's
    M2M client therefore cannot inherit the report path."""
    stack = (ROOT / "infra" / "lib" / "orchestration-stack.ts").read_text()
    # The named-Client permit form is present for both report actions.
    assert 'principal == Client::"${props.m2mClientId}"' in stack
    assert 'action == GalaxyIdentity::Action::"manageServiceOrder"' in stack
    assert 'action == GalaxyIdentity::Action::"manageProductOrder"' in stack
    # The blanket form is NOT used for the report grants. The only ``principal
    # is Client`` that could appear would be a blanket grant — assert the
    # report statements bind the named client, and that no report statement
    # uses the ``principal is Client`` form.
    report_block = stack[stack.index("serviceOrderReportStatement") :]
    assert (
        "principal is Client"
        not in report_block.split("productOrderReportStatement")[0]
    )


def test_e_queue_policy_producer_trust_invariant() -> None:
    """m-0919/m-1119: the delivery-queue producer-trust invariant —
    ``sqs:SendMessage`` ONLY from EventBridge (events.amazonaws.com) from this
    account over TLS, plus an explicit Deny of non-TLS requests. No user-facing
    or cross-service principal can produce."""
    stack = (ROOT / "infra" / "lib" / "orchestration-stack.ts").read_text()
    # The EventBridge-only SendMessage grant.
    assert "new iam.ServicePrincipal('events.amazonaws.com')" in stack
    assert "actions: ['sqs:SendMessage']" in stack
    assert "'aws:SourceAccount'" in stack
    assert "'aws:SecureTransport': 'true'" in stack
    # The explicit non-TLS Deny (AwsSolutions-SQS4).
    assert "iam.Effect.DENY" in stack
    assert "'aws:SecureTransport': 'false'" in stack


def test_e_cedar_policy_text_matches_the_stacks() -> None:
    """Drift guard: the policy statements mirrored in this module (and the
    real-Cedar test below) must match the ones the stacks deploy. If a stack
    changes a statement, this test fails and the mirror must be updated."""
    identity = (ROOT / "infra" / "lib" / "identity-stack.ts").read_text()
    orch = (ROOT / "infra" / "lib" / "orchestration-stack.ts").read_text()
    fragments = [
        (identity, 'action == GalaxyIdentity::Action::"orchestrationCommand"'),
        (identity, 'action == GalaxyIdentity::Action::"viewOrchestrationData"'),
        (identity, 'principal.roles.contains("orderOperations")'),
        (identity, 'principal.roles.contains("integrationEngineer")'),
        (orch, 'principal == Client::"${props.m2mClientId}"'),
        (orch, 'context.sourceComponent == "orchestration"'),
    ]
    for source, fragment in fragments:
        assert fragment in source, (
            f"the deployed policy set drifted — {fragment!r} is no longer in "
            "the stack source; update the mirror"
        )


# ---------------------------------------------------------------------------
# (f) TM-ORCH-08/09 — injection + mass assignment at the router boundary
# ---------------------------------------------------------------------------

#: A hostile SQL-injection payload (a classic tautology + comment).
_HOSTILE = "x'; DROP TABLE orchestration_plan; --"


def test_f_hostile_filter_never_reaches_sql_text() -> None:
    """TM-ORCH-09: a hostile ``orderId``/``serviceOrderId``/``state``/``siteId``
    filter is a bound parameter or rejected — the hostile value never appears in
    any SQL text (the fake DSQL records every statement)."""
    conn = dsql()
    conn.executed.clear()
    result = call(
        "GET", f"{PROCESS_FLOWS}?orderId={_HOSTILE}&serviceOrderId={_HOSTILE}"
    )
    # Whatever the status (200 empty / 400), the hostile value is not in SQL.
    assert result.status in (200, 400)
    for sql, _params in conn.executed:
        assert "DROP TABLE" not in sql
        assert _HOSTILE not in sql


def test_f_hostile_fields_never_reaches_sql_text() -> None:
    """TM-ORCH-09: a hostile ``fields=`` value is rejected (400) or projected —
    never in SQL text (the selection is a post-query projection)."""
    conn = dsql()
    conn.executed.clear()
    result = call("GET", f"{_flow()}?fields={_HOSTILE}")
    assert result.status == 400  # an unknown attribute is rejected
    for sql, _params in conn.executed:
        assert "DROP TABLE" not in sql
        assert _HOSTILE not in sql


def test_f_hostile_paging_is_rejected_or_bounded() -> None:
    """TM-ORCH-09: a hostile paging value is rejected (400) or bounded — never
    in SQL text."""
    conn = dsql()
    conn.executed.clear()
    result = call("GET", f"{PROCESS_FLOWS}?offset={_HOSTILE}&limit={_HOSTILE}")
    assert result.status == 400
    for sql, _params in conn.executed:
        assert "DROP TABLE" not in sql


def test_f_hostile_path_id_is_404_never_in_sql() -> None:
    """TM-ORCH-09: a hostile ``{id}`` is UUID-validated before the query — a
    TMF-shaped 404, and the value never reaches SQL text."""
    conn = dsql()
    conn.executed.clear()
    result = call("GET", f"{_flow(_HOSTILE)}")
    assert result.status == 404
    for sql, _params in conn.executed:
        assert "DROP TABLE" not in sql
        assert _HOSTILE not in sql


@pytest.mark.parametrize(
    ("path", "body", "extra_key"),
    [
        (TRIGGER, {"serviceOrderId": SERVICE_ORDER_ID}, "state"),
        (TRIGGER, {"serviceOrderId": SERVICE_ORDER_ID}, "id"),
        (f"{_flow()}/amendment", {"revisionRef": "rev-2"}, "state"),
        (f"{_flow()}/cancellation", {"cancellationRef": "c-1"}, "state"),
        (f"{_task()}/actions", {"action": "retry"}, "state"),
        (f"{_task()}/actions", {"action": "retry"}, "itemId"),
        (f"{_task()}/actions", {"action": "retry"}, "planId"),
    ],
)
def test_f_mass_assignment_is_400_naming_the_key_and_stores_nothing(
    path: str, body: dict[str, Any], extra_key: str
) -> None:
    """TM-ORCH-08: every command body is closed
    (``additionalProperties: false``). A server-managed key or any key outside
    the allowlist is a TMF 400 **naming the key**, and nothing is stored."""
    if path == _task():
        seed_fallout_state(dsql())
    before_plans = len(dsql().tables.get("orchestration_plan", []))
    before_items = len(dsql().tables.get("orchestration_plan_item", []))
    result = call(
        "POST",
        path,
        headers={"Idempotency-Key": "k-mass-assign"},
        json_body={**body, extra_key: "evil"},
    )
    assert result.status == 400, result.body
    assert result.body["reason"] == "InvalidInput"
    assert extra_key in (result.body.get("message") or "")
    # Nothing is stored.
    assert len(dsql().tables.get("orchestration_plan", [])) == before_plans
    assert len(dsql().tables.get("orchestration_plan_item", [])) == before_items


# ===========================================================================
# Real-Cedar-engine verification of the deployed policy text (m-0015 lesson)
# ===========================================================================

#: The deployed Cedar policy statements for orchestration (mirrors
#: ``infra/lib/identity-stack.ts`` ``orchestrationCommandAccess`` /
#: ``orchestrationReadAccess`` + ``adminFullAccess`` and
#: ``infra/lib/orchestration-stack.ts`` ``OrchestrationServiceOrderReport`` /
#: ``OrchestrationProductOrderReport``). Kept in sync with the stacks by hand;
#: the ``test_e_cedar_policy_text_matches_the_stacks`` guard above fails if a
#: stack drifts. The M2M client id is the test's stand-in for the deploy-time
#: ``m2mClientId`` token.
_ORCH_DEPLOYED_POLICY_TEXT = """
permit(principal, action, resource) when { principal is User && principal.roles.contains("admin") };
permit(principal, action == GalaxyIdentity::Action::"orchestrationCommand", resource)
  when { principal is User && principal.roles.contains("orderOperations") };
permit(principal, action == GalaxyIdentity::Action::"viewOrchestrationData", resource)
  when { principal is User && (principal.roles.contains("orderOperations") || principal.roles.contains("integrationEngineer")) };
permit(principal == Client::"client-orchestration-m2m", action == GalaxyIdentity::Action::"manageServiceOrder", resource);
permit(principal == Client::"client-orchestration-m2m", action == GalaxyIdentity::Action::"manageProductOrder", resource);
"""

_ORCH_CEDAR_SCHEMA = {
    "GalaxyIdentity": {
        "entityTypes": {
            "User": {
                "shape": {
                    "type": "Record",
                    "attributes": {
                        "roles": {"type": "Set", "element": {"type": "String"}}
                    },
                }
            },
            "Client": {"shape": {"type": "Record", "attributes": {}}},
            "ProcessFlow": {"shape": {"type": "Record", "attributes": {}}},
            "PlanItem": {"shape": {"type": "Record", "attributes": {}}},
            "FalloutTask": {"shape": {"type": "Record", "attributes": {}}},
            "OrderStatus": {"shape": {"type": "Record", "attributes": {}}},
            "ServiceOrder": {"shape": {"type": "Record", "attributes": {}}},
            "ProductOrder": {"shape": {"type": "Record", "attributes": {}}},
        },
        "actions": {
            "orchestrationCommand": {
                "appliesTo": {
                    "principalTypes": ["User"],
                    "resourceTypes": ["ProcessFlow", "PlanItem", "FalloutTask"],
                }
            },
            "viewOrchestrationData": {
                "appliesTo": {
                    "principalTypes": ["User"],
                    "resourceTypes": [
                        "ProcessFlow",
                        "PlanItem",
                        "FalloutTask",
                        "OrderStatus",
                    ],
                }
            },
            "manageServiceOrder": {
                "appliesTo": {
                    "principalTypes": ["User", "Client"],
                    "resourceTypes": ["ServiceOrder"],
                }
            },
            "manageProductOrder": {
                "appliesTo": {
                    "principalTypes": ["User", "Client"],
                    "resourceTypes": ["ProductOrder"],
                }
            },
        },
    }
}


def _cedarpy():
    """Import cedarpy (the Rust Cedar engine) or None when absent."""
    try:
        import cedarpy

        return cedarpy
    except ImportError:
        return None


def _build_orch_cedar_engine():
    """Build the real-Cedar engine handles for the deployed orchestration
    policy set. Returns ``(policy_set, schema, entities)`` or raises.

    The policy text needs one semantics-preserving rewrite for cedarpy 4.x's
    standalone parser (the Verified Permissions single-namespace binding does
    not exist there): bare ``User``/``Client`` type references are
    namespace-qualified to ``GalaxyIdentity::User``/``GalaxyIdentity::Client``
    (the lookbehind keeps already-qualified references untouched). The policy
    uses the wildcard ``resource`` slot, so no entity-type-scope rewrite is
    needed.
    """
    import json
    import re

    from cedarpy import Entities, PolicySet, Schema

    text = _ORCH_DEPLOYED_POLICY_TEXT
    text = re.sub(r"(?<!:)\bUser\b", "GalaxyIdentity::User", text)
    text = re.sub(r"(?<!:)\bClient\b", "GalaxyIdentity::Client", text)

    policy_set = PolicySet.from_str(text)
    schema = Schema.from_json_str(json.dumps(_ORCH_CEDAR_SCHEMA))
    entities = [
        {
            "uid": {"__entity": {"type": "GalaxyIdentity::User", "id": "ops-1"}},
            "attrs": {"roles": ["orderOperations"]},
            "parents": [],
        },
        {
            "uid": {"__entity": {"type": "GalaxyIdentity::User", "id": "pm-1"}},
            "attrs": {"roles": ["customerProjectManager"]},
            "parents": [],
        },
        {
            "uid": {"__entity": {"type": "GalaxyIdentity::User", "id": "admin-1"}},
            "attrs": {"roles": ["admin"]},
            "parents": [],
        },
        {
            "uid": {"__entity": {"type": "GalaxyIdentity::User", "id": "ie-1"}},
            "attrs": {"roles": ["integrationEngineer"]},
            "parents": [],
        },
        {
            "uid": {
                "__entity": {
                    "type": "GalaxyIdentity::Client",
                    "id": ORCH_M2M_CLIENT_ID,
                }
            },
            "attrs": {},
            "parents": [],
        },
        {
            "uid": {
                "__entity": {
                    "type": "GalaxyIdentity::Client",
                    "id": "client-someone-else-m2m",
                }
            },
            "attrs": {},
            "parents": [],
        },
    ]
    entity_handles = Entities.from_json_str(json.dumps(entities), schema)
    return policy_set, schema, entity_handles


def _orch_cedar_decide(
    policy_set: Any,
    schema: Any,
    entities: Any,
    *,
    principal_type: str,
    principal_id: str,
    action: str,
    resource_type: str,
    resource_id: str = "res-1",
) -> str:
    from cedarpy import is_authorized

    request = {
        "principal": f'GalaxyIdentity::{principal_type}::"{principal_id}"',
        "action": f'GalaxyIdentity::Action::"{action}"',
        "resource": f'GalaxyIdentity::{resource_type}::"{resource_id}"',
        "context": {},
    }
    decision = is_authorized(request, policy_set, entities, schema).decision
    name = str(getattr(decision, "name", decision))
    # Verified Permissions semantics: only an explicit ALLOW permits. Cedar
    # distinguishes "Deny" (an applicable policy set with no matching permit)
    # from "NoDecision" (the action's principalTypes exclude this principal —
    # e.g. a Client on a User-only action); both mean "no access", so the
    # security property (Allow vs not-Allow) is what this test pins.
    return "Allow" if name == "Allow" else "Deny"


@pytest.mark.skipif(
    _cedarpy() is None,
    reason="real-Cedar verification needs cedarpy: uv run --with cedarpy pytest tests/security",
)
def test_real_cedar_orchestration_gates_and_named_client_report_grants() -> None:
    """The **real Cedar engine** (cedarpy, the Rust Cedar reference
    implementation) evaluates the deployed policy text: the TMF701 gates are
    role-keyed (order-operations accepted, a customer PM denied on BOTH actions
    — TM-ORCH-01, admin rides the blanket, integrationEngineer reads but not
    commands), and the named-Client report grants let the orchestration M2M
    client through while denying any other Client (TM-ORCH-05 — never a blanket
    ``principal is Client``)."""
    policy_set, schema, entities = _build_orch_cedar_engine()

    def decide(principal_type, principal_id, action, resource_type):
        return _orch_cedar_decide(
            policy_set,
            schema,
            entities,
            principal_type=principal_type,
            principal_id=principal_id,
            action=action,
            resource_type=resource_type,
        )

    # --- orchestrationCommand (commands) ---
    assert decide("User", "ops-1", "orchestrationCommand", "ProcessFlow") == "Allow"
    assert decide("User", "pm-1", "orchestrationCommand", "ProcessFlow") == "Deny"
    assert decide("User", "admin-1", "orchestrationCommand", "ProcessFlow") == "Allow"
    assert decide("User", "ie-1", "orchestrationCommand", "ProcessFlow") == "Deny"
    # The M2M client never calls the TMF701 API (User principals only).
    assert (
        decide("Client", ORCH_M2M_CLIENT_ID, "orchestrationCommand", "ProcessFlow")
        == "Deny"
    )

    # --- viewOrchestrationData (reads) — TM-ORCH-01 ---
    assert decide("User", "ops-1", "viewOrchestrationData", "ProcessFlow") == "Allow"
    assert decide("User", "pm-1", "viewOrchestrationData", "ProcessFlow") == "Deny"
    assert decide("User", "admin-1", "viewOrchestrationData", "ProcessFlow") == "Allow"
    assert decide("User", "ie-1", "viewOrchestrationData", "ProcessFlow") == "Allow"
    assert (
        decide("Client", ORCH_M2M_CLIENT_ID, "viewOrchestrationData", "ProcessFlow")
        == "Deny"
    )

    # --- named-Client report grants — TM-ORCH-05 ---
    assert (
        decide("Client", ORCH_M2M_CLIENT_ID, "manageServiceOrder", "ServiceOrder")
        == "Allow"
    )
    assert (
        decide("Client", ORCH_M2M_CLIENT_ID, "manageProductOrder", "ProductOrder")
        == "Allow"
    )
    # Another component's M2M client cannot inherit the report path (never a
    # blanket `principal is Client`).
    assert (
        decide(
            "Client", "client-someone-else-m2m", "manageServiceOrder", "ServiceOrder"
        )
        == "Deny"
    )
    assert (
        decide(
            "Client", "client-someone-else-m2m", "manageProductOrder", "ProductOrder"
        )
        == "Deny"
    )
    # A user without the grant is denied (admin rides the blanket).
    assert decide("User", "pm-1", "manageServiceOrder", "ServiceOrder") == "Deny"
    assert decide("User", "admin-1", "manageServiceOrder", "ServiceOrder") == "Allow"
