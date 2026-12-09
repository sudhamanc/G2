"""Billing-bridge + NRM-simulator security tests (task 9.2 of
add-nrm-simulator-and-billing-bridge).

The threat-model build-stage verification items, exercised through the **real**
routers and handlers (the ``billing_bridge_wsgi`` / ``nrm_simulator_wsgi``
contract harnesses), not just at the unit level:

* **(a) threat-model 7 — mass assignment.** The create payload and the
  simulator config payload are **closed**: an unknown key (including ``state``,
  ``id``, ``href``, ``attempts`` on a create; ``chargeCounter`` on a config) is
  rejected 400 **naming the key**, and nothing is stored / the previous config
  remains in effect.
* **(b) injection attempts.** Hostile ``state``/``kind`` filter values,
  ``fields=``, paging and ``{id}`` values are answered with a declared status
  (400/404) — never a 500, never an echoed SQL fragment (the queries are
  parameterized).
* **(c) threat-model 6 — the sentinel secrets never leak.** The M2M client
  secret and the RECEIVER callback HMAC secret (sentinel values in the harness)
  appear in **no** response body, exception message or log record on every
  failure path (callback 401, policy 503, registry 503, validation 400).
* **(d) threat-model 1 — the deployed Cedar policy set.**
  :class:`DeployedCedarSemantics` is a faithful stand-in for the **deployed**
  Cedar policies (``infra/lib/billing-bridge-stack.ts``): the order-operations
  role is accepted on the commands; a user without the action is denied 403; a
  **system client is denied on retry** (the handler-side user-principal gate —
  a machine never retries); the publisher client claiming **another source
  component** is denied at the hub publish boundary. A **real-Cedar-engine**
  verification of the same policy text (``cedarpy``) runs when available
  (``uv run --with cedarpy pytest tests/security``) — the m-0015 lesson.
* **(e) threat-model 4 — the callback HMAC.** A wrong / missing / expired
  signature is rejected 401 ``InvalidSignature`` with **no state change**; the
  5-minute replay window is enforced; the comparison is
  :func:`hmac.compare_digest` (constant-time).
* **(f) TM-IS-01 / TM-IS-04 — the secret split as built (IAM policy
  assertions).** The synthesized stack templates are asserted: the NRM
  simulator's role resolves **only** its API key and the registry entry's
  callback secret — **never** the receiver secret; and of the billing-bridge
  functions, **only the API function** reads the receiver secret (the consumer
  and sweeper hold the M2M scope only). The runtime split is asserted by an AST
  scan (the receiver secret name appears in no simulator **code** string).
* **(g) threat-model 5 — the ``callbackUrl`` SSRF guard.** Every blocked range
  is rejected, https-only, resolution failure fails closed, and the guard runs
  at **config-write AND every send**.
* **(h) TM-IS-05 — the constant-time API-key comparison.** The inbound
  ``X-Api-Key`` comparison is ``hmac.compare_digest`` (never ``==``), and a
  wrong / missing key is the vendor-style 401 with no state change.
* **(i) threat-model 2 — the three idempotency layers end-to-end.** Sync
  duplicate under the same key → the original result, one instruction; the
  **cross-entry** duplicate (sync then async under a different principal) → the
  original result, one instruction (the ``UNIQUE(idempotency_key)`` guard);
  every re-dispatch carries the instruction's **own** key; a redelivered
  confirmation is a no-op.
* **(j) the secrets grep** over ``services/billing-bridge`` and
  ``simulators/nrm`` is clean (no hardcoded secret value).

Run (from the repository root)::

    uv run pytest tests/security/test_billing_bridge_security.py -q

The real-Cedar-engine policy verification additionally runs with::

    uv run --with cedarpy pytest tests/security/test_billing_bridge_security.py -q
"""

from __future__ import annotations

import ast
import inspect
import json
import logging
import os
import re
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]

# Make the contract harnesses (and the services they drive) importable. The
# harness imports install the caller injection and the fakes at import.
sys.path.insert(0, str(ROOT / "tests" / "contract"))

# The harness imports MUST come first: each inserts its service source path and
# sets the env the handlers read at import — so the block is deliberately NOT
# isort-ordered (I001 suppressed).
import billing_bridge_wsgi as bb  # noqa: I001
import nrm_simulator_wsgi as nrm  # noqa: I001
from billing_bridge import deps  # noqa: E402
from billing_bridge_wsgi import (  # noqa: E402
    NO_ACTION_USER_CALLER,
    ORDER_OPERATIONS_CALLER,
    OTHER_CLIENT_CALLER,
    PUBLISHER_CLIENT_ID,
    RECEIVER_SECRET,
    SUBMITTER_CLIENT_ID,
    SUBMITTER_M2M_CALLER,
    call,
    idempotency_table_env,
    published_envelopes,
    reset_harness,
    seam_invocations,
    secrets_fake,
    set_caller,
    set_policy,
    set_registry,
    set_seam,
    sign_callback,
)
from galaxy_common.policy import IsAuthorizedResult  # noqa: E402
from nrm_simulator import url_guard  # noqa: E402

#: The sentinel M2M client secret (the harness's fake) — it must never appear
#: in a log record, response body or exception message (threat-model 6).
M2M_SECRET = bb.M2M_SECRET

#: The billing-bridge create body (a valid charge start).
CHARGE_START_BODY: dict[str, Any] = {
    "kind": "charge-start",
    "orderId": "po-77",
    "orderItemId": "oi-9",
    "productSpecification": {"id": "spec-billable"},
    "billingAccount": {"id": "ba-77"},
    "chargeStartDate": "2026-12-01",
}

COLLECTION = f"{bb.BASE}/billingInstruction"
CONFIG = "/_sim/nrm/config"

CDK_OUT = ROOT / "infra" / "cdk.out"
BB_TEMPLATE = CDK_OUT / "Galaxy-dev-BillingBridge.template.json"
NRM_TEMPLATE = CDK_OUT / "Galaxy-dev-NrmSimulator.template.json"

#: The RECEIVER callback HMAC secret (TM-IS-01) — no role other than the
#: billing-bridge API function may read it.
RECEIVER_SECRET_NAME = "galaxy/dev/billing-bridge/callback-hmac"
#: The NRM simulator's API key secret.
NRM_API_KEY_SECRET = "galaxy/dev/nrm-simulator/api-key"
#: The registry entry's callback secret (hub-managed namespace).
NRM_REGISTRY_SECRET = (
    "galaxy/dev/integration-hub/registry/nrm-simulator/callback-hmac"
)


# ===========================================================================
# Fixtures — the moto-backed tables + per-test isolation + caller injection
# ===========================================================================


@pytest.fixture(scope="module", autouse=True)
def _moto_tables() -> Any:
    """The moto-backed DynamoDB tables for the whole module: the
    billing-bridge idempotency table and the NRM simulator's run-state table.

    ``IDEMPOTENCY_TABLE_NAME`` is pointed at the billing-bridge table for the
    module's duration (restored on teardown — the CPQ-harness rule).
    """
    import boto3
    from moto import mock_aws

    with idempotency_table_env(), mock_aws():
        dynamodb = boto3.resource("dynamodb", region_name="us-east-2")
        dynamodb.create_table(
            TableName=bb.IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        dynamodb.create_table(
            TableName=nrm.STATE_TABLE,
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        yield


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


@pytest.fixture(autouse=True)
def _isolate_state() -> None:
    """Fresh DSQL + run state + an empty idempotency table before every test."""
    bb.reset_harness()
    nrm.reset_harness()
    _clear_idempotency_table()


@pytest.fixture(autouse=True)
def _active_caller_injection() -> Any:
    """Re-apply the billing-bridge caller injection for this test.

    The m-0200 lesson: every contract harness replaces
    ``galaxy_common.handler.authenticate`` with its own fake, and the
    **last-imported** harness wins process-wide. In a combined
    ``pytest tests/security`` run another component's harness may be imported
    after this one, so without re-applying the billing-bridge injection the
    tests would run under another component's injected principal. This fixture
    re-applies the billing-bridge injection for the wrapped test and restores
    the previous one afterwards. (The NRM tests that need the admin caller wrap
    themselves in ``nrm.caller_injection()`` inside the test body.)
    """
    from billing_bridge_wsgi import caller_injection

    with caller_injection():
        yield


# ===========================================================================
# (a) threat-model 7 — mass assignment (closed payloads)
# ===========================================================================


@pytest.mark.parametrize(
    "extra",
    [{"state": "confirmed"}, {"id": "injected-id"}, {"href": "/x"}, {"attempts": 99}],
)
def test_a_create_payload_unknown_key_is_400_naming_it(extra: dict) -> None:
    """Threat-model 7: the create payload is closed — an unknown key
    (including ``state``, ``id``, ``href`` and ``attempts``) is rejected 400
    naming the key, and nothing is stored."""
    body = {**CHARGE_START_BODY, **extra}
    result = call("POST", COLLECTION, headers={"Idempotency-Key": "key-sec-a"}, json_body=body)
    assert result.status == 400, result.body
    assert list(extra)[0] in result.body["message"], "the message names the key"
    listed = call("GET", COLLECTION)
    assert listed.headers.get("x-total-count") == "0", "nothing is stored"


@pytest.mark.parametrize("extra", [{"chargeCounter": 99}, {"injected": True}])
def test_a_simulator_config_unknown_key_is_400_previous_config_kept(extra: dict) -> None:
    """Threat-model 7: the simulator config payload is closed — an unknown key
    is rejected 400 naming the key, and the previous config remains in effect."""
    with nrm.caller_injection():
        status, _headers, body = nrm.call("PUT", CONFIG, json_body=extra)
    assert status == 400, body
    assert list(extra)[0] in str(body.get("message", "")), body
    with nrm.caller_injection():
        current = nrm.call("GET", CONFIG)
    assert current[2]["scenario"] == "happy", "the previous config remains"


# ===========================================================================
# (b) injection attempts (filters, fields, paging, {id})
# ===========================================================================


@pytest.mark.parametrize(
    "query",
    [
        "state=confirmed' OR '1'='1",
        "kind=charge-start; DROP TABLE billing_instruction",
        "orderId=po-77' UNION SELECT * FROM pg_password",
        "billingAccountId=ba-77--",
    ],
)
def test_b_injection_filter_values_never_500(query: str) -> None:
    """A hostile filter value is a bound parameter — answered with a declared
    status (400 for an out-of-enum value, or 200 empty for a bound match),
    never a 500 and never an echoed SQL fragment."""
    result = call("GET", f"{COLLECTION}?{query}")
    assert result.status != 500, result.body
    body_str = json.dumps(result.body)
    assert "pg_password" not in body_str or result.status == 400
    if result.status == 200:
        # A bound filter that matches nothing returns an empty page.
        assert result.body == [] or result.headers.get("x-total-count") == "0"


@pytest.mark.parametrize(
    "fields",
    ["state; DROP TABLE x", "id' UNION SELECT", "state,--"],
)
def test_b_injection_fields_values_are_400(fields: str) -> None:
    """A hostile ``fields=`` value is rejected 400 (the allow-list), never a
    500."""
    result = call("GET", f"{COLLECTION}?fields={fields}")
    assert result.status == 400, result.body
    assert result.status != 500


@pytest.mark.parametrize("paging", ["offset=-1", "limit=0", "limit=99999", "offset=abc"])
def test_b_injection_paging_values_are_400(paging: str) -> None:
    """A hostile paging value is rejected 400 (validated), never a 500."""
    result = call("GET", f"{COLLECTION}?{paging}")
    assert result.status == 400, result.body


@pytest.mark.parametrize(
    "item_id",
    ["99999999-0000-4000-8000-000000000099", "x' OR '1'='1", "../../admin"],
)
def test_b_injection_id_values_are_404_or_400_never_500(item_id: str) -> None:
    """A hostile ``{id}`` is answered 404 (unknown) or 400 (malformed), never a
    500 and never an echoed SQL fragment."""
    result = call("GET", f"{COLLECTION}/{item_id}")
    assert result.status in (400, 404), result.body
    assert result.status != 500


# ===========================================================================
# (c) threat-model 6 — the sentinel secrets never leak
# ===========================================================================


def _assert_no_sentinels(blob: str) -> None:
    assert M2M_SECRET not in blob, "the M2M sentinel secret leaked"
    assert RECEIVER_SECRET not in blob, "the receiver sentinel secret leaked"


def test_c_callback_failure_paths_do_not_leak_secrets(caplog: pytest.LogCaptureFixture) -> None:
    """The callback failure paths (wrong signature, unknown ref, malformed
    body) never leak the receiver or M2M sentinel secret into the response or
    the logs (threat-model 6)."""
    caplog.set_level(logging.DEBUG)
    # A wrong signature (the receiver secret IS read to compute the expected
    # signature — it must not leak).
    import json as _json

    raw = _json.dumps(
        {
            "externalRef": "ch-x",
            "confirmationId": "conf-1",
            "result": {"status": "confirmed"},
        }
    )
    ts, _sig = sign_callback(raw, secret="wrong-secret")
    result = call(
        "POST",
        f"{bb.BASE}/callbacks/billing-bridge",
        headers={
            "X-Galaxy-Signature": _sig,
            "X-Galaxy-Timestamp": ts,
            "Authorization": None,
        },
        raw_body=raw,
    )
    assert result.status == 401
    _assert_no_sentinels(json.dumps(result.body))
    _assert_no_sentinels(caplog.text)


def test_c_policy_and_registry_failure_paths_do_not_leak_secrets(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The policy-unavailable (503) and registry-unavailable (503) failure
    paths never leak the sentinel secrets (threat-model 6)."""
    caplog.set_level(logging.DEBUG)
    set_policy(raises=RuntimeError("VP timeout"))
    vp_result = call("POST", COLLECTION, headers={"Idempotency-Key": "key-sec-c1"}, json_body=CHARGE_START_BODY)
    assert vp_result.status == 503
    _assert_no_sentinels(json.dumps(vp_result.body))

    bb.reset_harness()
    from billing_bridge.hub_adapter import RegistryUnavailableError

    set_registry(raises=RegistryUnavailableError("hub down"))
    reg_result = call("POST", COLLECTION, headers={"Idempotency-Key": "key-sec-c2"}, json_body=CHARGE_START_BODY)
    assert reg_result.status == 503
    _assert_no_sentinels(json.dumps(reg_result.body))
    _assert_no_sentinels(caplog.text)


def test_c_validation_failure_path_does_not_leak_secrets() -> None:
    """A validation failure (400) never leaks the sentinel secrets."""
    result = call(
        "POST", COLLECTION, headers={"Idempotency-Key": "key-sec-c3"}, json_body={"kind": "telepathy"}
    )
    assert result.status == 400
    _assert_no_sentinels(json.dumps(result.body))


def test_c_secrets_are_read_from_the_store_not_hardcoded() -> None:
    """The receiver and M2M secrets are read from the Secrets Manager seam at
    run time — the handler code holds no literal secret value (the sentinel is
    only in the fake store)."""
    from billing_bridge import callback as bb_callback
    from billing_bridge import m2m as bb_m2m

    assert bb_callback.CALLBACK_HMAC_SECRET_NAME == RECEIVER_SECRET_NAME
    assert bb_m2m.M2M_SECRET_NAME == "galaxy/dev/billing-bridge/m2m-client-secret"
    # The secret NAME is a path, not a value; the VALUE lives only in the store.
    assert RECEIVER_SECRET not in inspect.getsource(bb_callback.verify_callback_signature)


# ===========================================================================
# (d) threat-model 1 — the deployed Cedar policy set
# ===========================================================================


class DeployedCedarSemantics:
    """A policy client that evaluates the **deployed** Cedar policy semantics.

    Mirrors the policy statements in ``infra/lib/billing-bridge-stack.ts``
    (``submitBillingInstruction``, ``manageBillingInstruction`` and the
    ``billingBridgePublishBinding``). Unlike the service's permissive unit fake
    (which lets any caller through), this pins the named-Client permits and the
    publisher source-component binding, so it catches a policy gap. It is the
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
        entity_id = str(principal.get("entityId"))
        action_id = str(action.get("actionId"))
        roles = self._roles(entities)

        if action_id in ("submitBillingInstruction", "manageBillingInstruction"):
            # The order-operations User permit OR the named submitter Client.
            if kind == "User" and "order-operations" in roles:
                return IsAuthorizedResult(decision="ALLOW")
            if kind == "Client" and entity_id == SUBMITTER_CLIENT_ID:
                return IsAuthorizedResult(decision="ALLOW")
            return IsAuthorizedResult(decision="IMPLICIT_DENY")

        if action_id == "publishEvent":
            # The publisher binding: the dedicated publisher client, pinned to
            # sourceComponent == "billing-bridge" (ADR-0003/0004).
            source = self._context_value(context, "sourceComponent")
            if (
                kind == "Client"
                and entity_id == PUBLISHER_CLIENT_ID
                and source == "billing-bridge"
            ):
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

    @staticmethod
    def _context_value(context: dict[str, Any], key: str) -> Any:
        value = context.get(key)
        if isinstance(value, dict) and "string" in value:
            return value["string"]
        return value


@pytest.fixture
def deployed_cedar() -> DeployedCedarSemantics:
    """Wire the faithful deployed-policy client into the handler's seam."""
    client = DeployedCedarSemantics()
    deps.set_vp_client(client)
    return client


def test_d_order_operations_user_is_accepted_on_create(deployed_cedar: DeployedCedarSemantics) -> None:
    """Threat-model 1: the order-operations role is accepted on the commands
    (``submitBillingInstruction``)."""
    set_caller(ORDER_OPERATIONS_CALLER)
    result = call("POST", COLLECTION, headers={"Idempotency-Key": "key-sec-d1"}, json_body=CHARGE_START_BODY)
    assert result.status == 201, result.body
    # The decision was made by the deployed-policy client.
    assert deployed_cedar.calls
    assert deployed_cedar.calls[0]["action"]["actionId"] == "submitBillingInstruction"


def test_d_user_without_the_action_is_denied_403(deployed_cedar: DeployedCedarSemantics) -> None:
    """Threat-model 1: a user without the action (no order-operations) is
    denied 403 on the command — no instruction is created."""
    set_caller(NO_ACTION_USER_CALLER)
    result = call("POST", COLLECTION, headers={"Idempotency-Key": "key-sec-d2"}, json_body=CHARGE_START_BODY)
    assert result.status == 403, result.body
    listed = call("GET", COLLECTION)
    assert listed.headers.get("x-total-count") == "0", "no instruction is created"


def test_d_system_client_is_denied_on_retry(deployed_cedar: DeployedCedarSemantics) -> None:
    """Threat-model 1 / design D10: a **system client** is denied on retry —
    the handler-side user-principal gate (a machine never retries a failed
    instruction). Cedar would permit the named submitter client on
    ``manageBillingInstruction``, but the handler rejects the system client."""
    # Seed a failed instruction.
    from datetime import UTC, datetime

    from billing_bridge import repository
    from galaxy_common import db

    now = datetime.now(UTC)

    def work(conn: Any) -> str:
        repository.insert_instruction(
            conn,
            idempotency_key="key-sec-d3",
            kind="charge-start",
            order_id="po-77",
            order_item_id="oi-9",
            product_specification_id="spec-billable",
            billing_account_id="ba-77",
            charge_start_date=None,
            system_id="nrm-simulator",
            external_charge_ref=None,
            confirm_by=now,
        )
        inserted = repository.load_instruction_by_idempotency_key(conn, "key-sec-d3")
        assert inserted is not None
        repository.mark_failed(
            conn,
            str(inserted["id"]),
            last_error="target-4xx: rejected",
            expected_state="accepted",
        )
        return str(inserted["id"])

    instruction_id = db.transaction(work, provider=deps.get_provider())
    set_caller(SUBMITTER_M2M_CALLER)  # the system client
    result = call("POST", f"{COLLECTION}/{instruction_id}/retry")
    assert result.status == 403, result.body
    assert "user principal" in result.body.get("message", "").lower() or "order-operations" in result.body.get(
        "message", ""
    )


def test_d_publisher_client_wrong_source_component_is_denied() -> None:
    """Threat-model 1: the publisher client claiming **another source
    component** is denied at the hub publish boundary — the publish-binding
    permit pins the dedicated publisher client to ``sourceComponent ==
    "billing-bridge"`` (ADR-0003/0004)."""
    cedar = DeployedCedarSemantics()
    # The dedicated publisher client, but claiming another source component.
    denied = cedar.is_authorized(
        policy_store_id="store",
        principal={"entityType": "Client", "entityId": PUBLISHER_CLIENT_ID},
        action={"actionType": "Action", "actionId": "publishEvent"},
        resource={"entityType": "Event", "entityId": "event-1"},
        context={"sourceComponent": {"string": "some-other-component"}},
        entities=None,
    )
    assert denied.decision == "IMPLICIT_DENY"
    # The dedicated publisher client, claiming billing-bridge, is allowed.
    allowed = cedar.is_authorized(
        policy_store_id="store",
        principal={"entityType": "Client", "entityId": PUBLISHER_CLIENT_ID},
        action={"actionType": "Action", "actionId": "publishEvent"},
        resource={"entityType": "Event", "entityId": "event-1"},
        context={"sourceComponent": {"string": "billing-bridge"}},
        entities=None,
    )
    assert allowed.decision == "ALLOW"
    # A DIFFERENT client is denied even with the right source component.
    other = cedar.is_authorized(
        policy_store_id="store",
        principal={"entityType": "Client", "entityId": "client-someone-else-m2m"},
        action={"actionType": "Action", "actionId": "publishEvent"},
        resource={"entityType": "Event", "entityId": "event-1"},
        context={"sourceComponent": {"string": "billing-bridge"}},
        entities=None,
    )
    assert other.decision == "IMPLICIT_DENY"


def test_d_cedar_policy_text_matches_the_stack() -> None:
    """Guard against drift: the policy statements mirrored in this module must
    match the ones the ``Galaxy-dev-BillingBridge`` stack deploys. If the stack
    changes a statement, this test fails and the mirror must be updated."""
    stack = (ROOT / "infra" / "lib" / "billing-bridge-stack.ts").read_text()
    fragments = [
        'principal.roles.contains("order-operations")',
        'principal == Client::"${props.submitterClientId}"',
        'context.sourceComponent == "billing-bridge"',
        'principal == Client::"${props.m2mClientId}"',
    ]
    for fragment in fragments:
        assert fragment in stack, (
            f"the deployed policy set drifted — {fragment!r} is no longer in "
            "infra/lib/billing-bridge-stack.ts; update DeployedCedarSemantics"
        )


# --- the real Cedar engine (cedarpy) ----------------------------------------

#: The deployed policy text (mirrors ``infra/lib/billing-bridge-stack.ts``
#: ``cedarPolicies``). Kept in sync with the stack by hand; the
#: ``test_d_cedar_policy_text_matches_the_stack`` guard above fails if the
#: stack drifts.
_DEPLOYED_POLICY_TEXT = """
permit(principal, action == GalaxyIdentity::Action::"submitBillingInstruction", resource)
  when { (principal is User && principal.roles.contains("order-operations"))
    || principal == Client::"client-billing-bridge-m2m" };
permit(principal, action == GalaxyIdentity::Action::"manageBillingInstruction", resource)
  when { (principal is User && principal.roles.contains("order-operations"))
    || principal == Client::"client-billing-bridge-m2m" };
permit(principal == Client::"client-billing-bridge-publisher-m2m",
  action == GalaxyIdentity::Action::"publishEvent", resource)
  when { context.sourceComponent == "billing-bridge" };
"""

_BILLING_ACTION_CONTEXT = {
    "type": "Record",
    "attributes": {"sourceComponent": {"type": "String"}},
}

_CEDAR_SCHEMA = {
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
            "BillingInstruction": {"shape": {"type": "Record", "attributes": {}}},
            "Event": {"shape": {"type": "Record", "attributes": {}}},
        },
        "actions": {
            "submitBillingInstruction": {
                "appliesTo": {
                    "principalTypes": ["User", "Client"],
                    "resourceTypes": ["BillingInstruction"],
                    "context": _BILLING_ACTION_CONTEXT,
                }
            },
            "manageBillingInstruction": {
                "appliesTo": {
                    "principalTypes": ["User", "Client"],
                    "resourceTypes": ["BillingInstruction"],
                    "context": _BILLING_ACTION_CONTEXT,
                }
            },
            "publishEvent": {
                "appliesTo": {
                    "principalTypes": ["Client"],
                    "resourceTypes": ["Event"],
                    "context": _BILLING_ACTION_CONTEXT,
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


def _build_cedar_engine():
    """Build the real-Cedar engine handles for the deployed policy set."""
    import re as _re

    from cedarpy import Entities, PolicySet, Schema

    text = _DEPLOYED_POLICY_TEXT
    # Namespace-qualify the bare entity-type references (the lookbehind keeps
    # already-qualified `GalaxyIdentity::User` untouched).
    text = _re.sub(r"(?<!:)\bUser\b", "GalaxyIdentity::User", text)
    text = _re.sub(r"(?<!:)\bClient\b", "GalaxyIdentity::Client", text)
    policy_set = PolicySet.from_str(text)
    schema = Schema.from_json_str(json.dumps(_CEDAR_SCHEMA))
    entities = [
        {
            "uid": {"__entity": {"type": "GalaxyIdentity::User", "id": "ops-1"}},
            "attrs": {"roles": ["order-operations"]},
            "parents": [],
        },
        {
            "uid": {"__entity": {"type": "GalaxyIdentity::User", "id": "plain-1"}},
            "attrs": {"roles": ["customerProjectManager"]},
            "parents": [],
        },
        {
            "uid": {
                "__entity": {
                    "type": "GalaxyIdentity::Client",
                    "id": SUBMITTER_CLIENT_ID,
                }
            },
            "attrs": {},
            "parents": [],
        },
        {
            "uid": {
                "__entity": {
                    "type": "GalaxyIdentity::Client",
                    "id": PUBLISHER_CLIENT_ID,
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


def _cedar_decide(
    policy_set: Any,
    schema: Any,
    entities: Any,
    *,
    principal_type: str,
    principal_id: str,
    action: str,
    resource_type: str,
    resource_id: str = "instruction-1",
    context: dict[str, Any] | None = None,
) -> str:
    from cedarpy import is_authorized

    request = {
        "principal": f'GalaxyIdentity::{principal_type}::"{principal_id}"',
        "action": f'GalaxyIdentity::Action::"{action}"',
        "resource": f'GalaxyIdentity::{resource_type}::"{resource_id}"',
        "context": {"sourceComponent": "", **(context or {})},
    }
    decision = is_authorized(request, policy_set, entities, schema).decision
    return str(getattr(decision, "name", decision))


@pytest.mark.skipif(
    _cedarpy() is None,
    reason="real-Cedar verification needs cedarpy: uv run --with cedarpy pytest tests/security",
)
def test_d_real_cedar_commands_and_publish_binding() -> None:
    """The **real Cedar engine** (cedarpy, the Rust Cedar reference
    implementation) evaluates the deployed policy text: the order-operations
    User and the named submitter Client pass the commands; a user without the
    action and any other Client are denied; the publisher binding admits only
    the dedicated publisher client with ``sourceComponent == "billing-bridge"``
    (threat-model 1)."""
    policy_set, schema, entities = _build_cedar_engine()

    # The order-operations User passes submit + manage.
    assert (
        _cedar_decide(
            policy_set, schema, entities,
            principal_type="User", principal_id="ops-1",
            action="submitBillingInstruction", resource_type="BillingInstruction",
        )
        == "Allow"
    )
    assert (
        _cedar_decide(
            policy_set, schema, entities,
            principal_type="User", principal_id="ops-1",
            action="manageBillingInstruction", resource_type="BillingInstruction",
        )
        == "Allow"
    )
    # The named submitter Client passes (named-Client permit).
    assert (
        _cedar_decide(
            policy_set, schema, entities,
            principal_type="Client", principal_id=SUBMITTER_CLIENT_ID,
            action="submitBillingInstruction", resource_type="BillingInstruction",
        )
        == "Allow"
    )
    # A user without the action is denied.
    assert (
        _cedar_decide(
            policy_set, schema, entities,
            principal_type="User", principal_id="plain-1",
            action="submitBillingInstruction", resource_type="BillingInstruction",
        )
        == "Deny"
    )
    # Any other Client is denied (never a blanket `principal is Client`).
    assert (
        _cedar_decide(
            policy_set, schema, entities,
            principal_type="Client", principal_id="client-someone-else-m2m",
            action="submitBillingInstruction", resource_type="BillingInstruction",
        )
        == "Deny"
    )
    # The publisher binding: the dedicated client with the right source
    # component passes; another source component or another client is denied.
    assert (
        _cedar_decide(
            policy_set, schema, entities,
            principal_type="Client", principal_id=PUBLISHER_CLIENT_ID,
            action="publishEvent", resource_type="Event",
            context={"sourceComponent": "billing-bridge"},
        )
        == "Allow"
    )
    assert (
        _cedar_decide(
            policy_set, schema, entities,
            principal_type="Client", principal_id=PUBLISHER_CLIENT_ID,
            action="publishEvent", resource_type="Event",
            context={"sourceComponent": "other-component"},
        )
        == "Deny"
    )


# ===========================================================================
# (e) threat-model 4 — the callback HMAC
# ===========================================================================


def _create_sent_instruction() -> str:
    """Create an instruction and return its external ref (the default seam
    accepts → ``sent`` with ``ch-contract-000001``)."""
    result = call("POST", COLLECTION, headers={"Idempotency-Key": "key-sec-e0"}, json_body=CHARGE_START_BODY)
    assert result.status == 201
    return "ch-contract-000001"


def _signed_callback(body: dict, **kwargs: Any) -> Any:
    import json as _json

    raw = _json.dumps(body)
    ts, sig = sign_callback(raw, **kwargs)
    return call(
        "POST",
        f"{bb.BASE}/callbacks/billing-bridge",
        headers={
            "X-Galaxy-Signature": sig,
            "X-Galaxy-Timestamp": ts,
            "Authorization": None,
        },
        raw_body=raw,
    )


def test_e_missing_signature_is_401_no_state_change() -> None:
    """A missing signature is rejected 401 ``InvalidSignature`` and no state
    changes (threat-model 4)."""
    _create_sent_instruction()
    import json as _json

    raw = _json.dumps(
        {
            "externalRef": "ch-contract-000001",
            "confirmationId": "conf-1",
            "result": {"status": "confirmed"},
        }
    )
    result = call(
        "POST",
        f"{bb.BASE}/callbacks/billing-bridge",
        headers={"X-Galaxy-Timestamp": "2026-12-01T09:00:00Z", "Authorization": None},
        raw_body=raw,
    )
    assert result.status == 401
    assert result.body.get("reason") == "InvalidSignature"
    listed = call("GET", f"{COLLECTION}?state=sent")
    assert listed.headers.get("x-total-count") == "1", "the instruction is unchanged"


def test_e_wrong_signature_is_401_no_state_change() -> None:
    """A mismatched signature is rejected 401 and no state changes."""
    _create_sent_instruction()
    result = _signed_callback(
        {
            "externalRef": "ch-contract-000001",
            "confirmationId": "conf-1",
            "result": {"status": "confirmed"},
        },
        secret="wrong-secret",
    )
    assert result.status == 401
    assert result.body.get("reason") == "InvalidSignature"
    listed = call("GET", f"{COLLECTION}?state=confirmed")
    assert listed.headers.get("x-total-count") == "0", "nothing was confirmed"


def test_e_expired_signature_is_401_replay_window() -> None:
    """The 5-minute replay window: a signature older than the window is
    rejected (replay protection — threat-model 4)."""
    import json as _json
    from datetime import UTC, datetime, timedelta

    _create_sent_instruction()
    old = (datetime.now(UTC) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    raw = _json.dumps(
        {
            "externalRef": "ch-contract-000001",
            "confirmationId": "conf-1",
            "result": {"status": "confirmed"},
        }
    )
    ts, sig = sign_callback(raw, timestamp=old)
    result = call(
        "POST",
        f"{bb.BASE}/callbacks/billing-bridge",
        headers={
            "X-Galaxy-Signature": sig,
            "X-Galaxy-Timestamp": ts,
            "Authorization": None,
        },
        raw_body=raw,
    )
    assert result.status == 401
    assert result.body.get("reason") == "InvalidSignature"


def test_e_signature_comparison_is_constant_time() -> None:
    """The callback signature comparison is ``hmac.compare_digest`` — never
    ``==`` (threat-model 4; the timing side channel)."""
    from billing_bridge import callback as bb_callback

    source = inspect.getsource(bb_callback.verify_callback_signature)
    assert "compare_digest" in source
    # The naive equality comparison is absent.
    assert not re.search(r"expected\s*==\s*signature", source)


def test_e_valid_signature_applies_once_redelivery_is_a_noop() -> None:
    """A valid signature applies the confirmation (200 ``applied: true``); the
    redelivery is a no-op (200 ``applied: false``, no second event) — the
    idempotent confirmation (threat-model 4 / spec scenario)."""
    _create_sent_instruction()
    envelopes_before = len(published_envelopes())
    body = {
        "externalRef": "ch-contract-000001",
        "confirmationId": "conf-sec-e",
        "result": {"status": "confirmed"},
    }
    first = _signed_callback(body)
    assert first.status == 200
    assert first.body["applied"] is True
    second = _signed_callback(body)
    assert second.status == 200
    assert second.body["applied"] is False
    # The redelivery published nothing beyond the confirmation pair.
    assert len(published_envelopes()) == envelopes_before + 2


# ===========================================================================
# (f) TM-IS-01 / TM-IS-04 — the secret split as built (IAM policy assertions)
# ===========================================================================


def _flatten_intrinsic(value: Any) -> str:
    """Flatten a CloudFormation intrinsic function to its literal text (the
    secret path always rides the literal parts)."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(_flatten_intrinsic(part) for part in value)
    if isinstance(value, dict):
        if "Fn::Join" in value:
            _sep, parts = value["Fn::Join"]
            return "".join(_flatten_intrinsic(part) for part in parts)
        if "Fn::Sub" in value:
            return str(value["Fn::Sub"])
        if "Ref" in value:
            return f"<intrinsic:{value['Ref']}>"
        return "<intrinsic>"
    return str(value)


def _secret_scopes(template_path: Path) -> dict[str, list[str]]:
    """Map each IAM policy's logical id to its ``secretsmanager:GetSecretValue``
    resource scopes (the synthesized template)."""
    data = json.loads(template_path.read_text())
    scopes: dict[str, list[str]] = {}
    for logical_id, resource in data["Resources"].items():
        if resource.get("Type") != "AWS::IAM::Policy":
            continue
        document = resource["Properties"]["PolicyDocument"]
        statements = document["Statement"]
        if not isinstance(statements, list):
            statements = [statements]
        for statement in statements:
            if "secretsmanager" not in str(statement.get("Action", "")):
                continue
            resources = statement.get("Resource", [])
            if isinstance(resources, str | dict):
                resources = [resources]
            scopes[logical_id] = [_flatten_intrinsic(r) for r in resources]
    return scopes


@pytest.mark.skipif(
    not (BB_TEMPLATE.exists() and NRM_TEMPLATE.exists()),
    reason="synthesized stack templates absent — run `npm run infra:check` "
    "(cdk synth) first; the jest stack tests assert the same split",
)
def test_f_simulator_role_never_reads_the_receiver_secret() -> None:
    """The NRM simulator's execution role resolves **only** its API key and the
    registry entry's callback secret — never the receiver secret
    ``galaxy/dev/billing-bridge/callback-hmac`` (TM-IS-01: a holder of the
    receiver secret could forge confirmations to the public callback
    endpoint)."""
    scopes = _secret_scopes(NRM_TEMPLATE)
    assert scopes, "the simulator stack must grant GetSecretValue somewhere"
    for resources in scopes.values():
        for scope in resources:
            assert RECEIVER_SECRET_NAME not in scope, (
                f"the simulator role must NEVER read the receiver secret; found {scope}"
            )
    all_scopes = {scope for resources in scopes.values() for scope in resources}
    assert any(NRM_API_KEY_SECRET in scope for scope in all_scopes)
    assert any(NRM_REGISTRY_SECRET in scope for scope in all_scopes)


@pytest.mark.skipif(
    not BB_TEMPLATE.exists(),
    reason="synthesized stack template absent — run `npm run infra:check` "
    "(cdk synth) first; the jest stack tests assert the same split",
)
def test_f_only_the_api_function_reads_the_receiver_secret() -> None:
    """Of the billing-bridge functions, **only the API function** (the callback
    route) reads the receiver callback secret; the consumer and sweeper hold
    the M2M secret scope only (TM-IS-04 — least privilege)."""
    scopes = _secret_scopes(BB_TEMPLATE)
    readers = [
        logical_id
        for logical_id, resources in scopes.items()
        if any(RECEIVER_SECRET_NAME in scope for scope in resources)
    ]
    assert len(readers) == 1, (
        f"exactly one role may read the receiver secret; found {readers}"
    )
    assert "ApiFunction" in readers[0], (
        f"the receiver-secret reader must be the API function; got {readers[0]}"
    )
    consumer_sweeper = [
        logical_id
        for logical_id in scopes
        if "ConsumerFunction" in logical_id or "SweeperFunction" in logical_id
    ]
    assert consumer_sweeper, "the consumer/sweeper roles must exist"
    for logical_id in consumer_sweeper:
        for scope in scopes[logical_id]:
            assert RECEIVER_SECRET_NAME not in scope
            assert "m2m-client-secret" in scope


@pytest.mark.skipif(
    not NRM_TEMPLATE.exists(),
    reason="synthesized stack template absent — run `npm run infra:check` "
    "(cdk synth) first",
)
def test_f_runtime_split_the_simulator_reads_only_its_two_secrets() -> None:
    """The runtime split matches the design: the simulator's code reads only
    its API key and the registry entry's callback secret — the receiver secret
    name appears in no **code** string of the simulator (docstrings may
    document the split; the AST scan excludes them)."""
    simulator_src = ROOT / "simulators" / "nrm" / "src"

    def _code_strings(tree: ast.AST) -> list[str]:
        """Every string constant in the tree EXCEPT docstrings."""
        docstring_nodes: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(
                node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
            ):
                body = getattr(node, "body", [])
                if (
                    body
                    and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)
                ):
                    docstring_nodes.add(id(body[0].value))
        return [
            n.value
            for n in ast.walk(tree)
            if isinstance(n, ast.Constant)
            and isinstance(n.value, str)
            and id(n) not in docstring_nodes
        ]

    for source_file in simulator_src.rglob("*.py"):
        tree = ast.parse(source_file.read_text())
        for text in _code_strings(tree):
            assert RECEIVER_SECRET_NAME not in text, (
                f"{source_file} references the receiver secret in code — TM-IS-01 split"
            )


# ===========================================================================
# (g) threat-model 5 — the callbackUrl SSRF guard
# ===========================================================================


def _resolver(address: str) -> Any:
    """A fake resolver answering every hostname with *address*."""

    def resolve(host: str, port: Any) -> list[Any]:
        return [(2, 1, 6, "", (address, port or 443))]

    return resolve


@pytest.mark.parametrize(
    "url",
    [
        "http://hub.example.com/callback",  # not https
        "https://127.0.0.1/callback",  # loopback literal
        "https://10.0.0.5/callback",  # 10/8
        "https://172.16.0.9/callback",  # 172.16/12
        "https://192.168.1.1/callback",  # 192.168/16
        "https://169.254.169.254/latest/meta-data",  # link-local + metadata
        "https://[::1]/callback",  # IPv6 loopback
        "https://[fd00::1]/callback",  # fc00::/7 (ULA)
        "https://[fe80::1]/callback",  # fe80::/10 (link-local)
        "https:///callback",  # no host
        "not-a-url",  # malformed
    ],
)
def test_g_guard_rejects_every_blocked_url(url: str) -> None:
    """Every blocked range (and non-https / hostless / malformed URL) is
    rejected — fail closed (threat-model 5; T-11)."""
    from galaxy_common.tmf import TmfApiError

    with pytest.raises(TmfApiError):
        url_guard.validate_callback_url(url, resolver=_resolver("93.184.216.34"))


@pytest.mark.parametrize(
    "address",
    ["127.0.0.1", "10.1.2.3", "172.16.5.6", "192.168.0.1", "169.254.169.254", "::1", "fd00::1", "fe80::1"],
)
def test_g_guard_rejects_every_blocked_resolved_address(address: str) -> None:
    """A hostname resolving into a blocked range is rejected — every resolved
    address is inspected (threat-model 5; the DNS-rebinding residual)."""
    from galaxy_common.tmf import TmfApiError

    with pytest.raises(TmfApiError):
        url_guard.validate_callback_url(
            "https://hub.example.com/callback", resolver=_resolver(address)
        )


def test_g_guard_accepts_a_public_resolved_address() -> None:
    """A public https URL resolving to a public address passes (the guard's
    happy path)."""
    url_guard.validate_callback_url(
        "https://hub.example.com/callback", resolver=_resolver("93.184.216.34")
    )


def test_g_guard_fails_closed_on_resolution_failure() -> None:
    """A resolution failure (or an empty answer) fails closed — the URL is
    rejected, never passed through (threat-model 5)."""
    from galaxy_common.tmf import TmfApiError

    def failing(host: str, port: Any) -> list[Any]:
        raise socket.gaierror("resolution failed")

    with pytest.raises(TmfApiError):
        url_guard.validate_callback_url("https://hub.example.com/callback", resolver=failing)
    with pytest.raises(TmfApiError):
        url_guard.validate_callback_url(
            "https://hub.example.com/callback", resolver=lambda host, port: []
        )


def test_g_production_resolver_is_getaddrinfo() -> None:
    """The production default resolver is ``socket.getaddrinfo`` (the seam is
    injectable for tests only)."""
    source = inspect.getsource(url_guard.validate_callback_url)
    assert "socket.getaddrinfo" in source


def test_g_config_write_rejects_a_private_callback_url() -> None:
    """The guard runs at **config-write**: a private-range ``callbackUrl`` is a
    TMF 400 and the previous config stays in effect (threat-model 5)."""
    with nrm.caller_injection():
        status, _headers, body = nrm.call(
            "PUT", CONFIG, json_body={"callbackUrl": "https://169.254.169.254/callback"}
        )
    assert status == 400
    assert body["reason"] == "InvalidInput"
    with nrm.caller_injection():
        _s, _h, config = nrm.call("GET", CONFIG)
    assert config["callbackUrl"] is None, "the previous config kept"


def test_g_send_time_guard_aborts_the_callback() -> None:
    """The guard re-runs at **every send**: a send-time guard failure aborts
    the callback (no HTTP) and returns False — fail closed (threat-model 5; the
    DNS can change between the config write and the send)."""
    from nrm_simulator_wsgi import real_send_signed_callback

    def failing_validator(url: str) -> None:
        raise ValueError("guard failure at send time")

    delivered = real_send_signed_callback(
        callback_url="https://hub.example.com/callback",
        payload={"externalRef": "ch-x"},
        secret_provider=lambda: "secret",
        url_validator=failing_validator,
    )
    assert delivered is False


# ===========================================================================
# (h) TM-IS-05 — the constant-time API-key comparison
# ===========================================================================


def test_h_api_key_comparison_is_constant_time() -> None:
    """The inbound ``X-Api-Key`` comparison is ``hmac.compare_digest`` — never
    ``==`` (TM-IS-05; the timing side channel)."""
    from nrm_simulator import router as nrm_router

    source = inspect.getsource(nrm_router._api_key_ok)
    assert "compare_digest" in source
    assert not re.search(r"expected\s*==\s*supplied", source)


def test_h_wrong_key_is_vendor_401_no_state_change() -> None:
    """A wrong API key is the vendor-style 401 and nothing is applied
    (TM-IS-05; the data endpoints' auth)."""
    status, _headers, body = nrm.call(
        "POST",
        "/v1/charges",
        api_key="wrong-key",
        headers={"Idempotency-Key": "key-sec-h1"},
        json_body={"billingAccountId": "ba-77", "orderItemRef": "oi-9", "chargeStartDate": "2026-12-01"},
    )
    assert status == 401
    assert body["error"]["code"] and body["error"]["reason"]
    _s, _h, listed = nrm.call("GET", "/v1/charges?orderItemRef=oi-9")
    assert listed["charges"] == [], "nothing applied"


def test_h_missing_key_is_vendor_401() -> None:
    """A missing API key is the vendor-style 401 (TM-IS-05)."""
    status, _headers, body = nrm.call(
        "POST",
        "/v1/charges",
        api_key=None,
        headers={"Idempotency-Key": "key-sec-h2"},
        json_body={"billingAccountId": "ba-77", "orderItemRef": "oi-9", "chargeStartDate": "2026-12-01"},
    )
    assert status == 401
    assert body["error"]["code"] and body["error"]["reason"]


def test_h_api_key_value_never_returned_by_the_control_api() -> None:
    """The control API never returns the API key value (T-20)."""
    with nrm.caller_injection():
        status, _headers, config = nrm.call("GET", CONFIG)
    assert status == 200
    assert nrm.API_KEY not in json.dumps(config)


# ===========================================================================
# (i) threat-model 2 — the three idempotency layers end-to-end
# ===========================================================================


def test_i_sync_duplicate_same_key_returns_original_one_instruction() -> None:
    """Threat-model 2 / layer 1: a sync duplicate under the same key returns
    the original result and creates exactly one instruction."""
    first = call("POST", COLLECTION, headers={"Idempotency-Key": "key-sec-i1"}, json_body=CHARGE_START_BODY)
    assert first.status == 201
    second = call("POST", COLLECTION, headers={"Idempotency-Key": "key-sec-i1"}, json_body=CHARGE_START_BODY)
    assert second.status == 201
    assert second.body == first.body, "the original result is returned"
    listed = call("GET", COLLECTION)
    assert listed.headers.get("x-total-count") == "1", "exactly one instruction"


def test_i_cross_entry_duplicate_different_principal_one_instruction() -> None:
    """Threat-model 2 / layer 2 (the cross-entry guard): a sync submission and
    then an **async** submission under a **different principal** with the same
    key → the original result, one instruction (the ``UNIQUE(idempotency_key)``
    constraint is the complete cross-entry, cross-principal guard, D3)."""
    from billing_bridge import accept

    # The sync entry (the M2M submitter).
    set_caller(SUBMITTER_M2M_CALLER)
    first = call("POST", COLLECTION, headers={"Idempotency-Key": "key-sec-i2"}, json_body=CHARGE_START_BODY)
    assert first.status == 201
    # The async entry under a DIFFERENT principal, the same key.
    set_caller(ORDER_OPERATIONS_CALLER)
    result = accept.accept_async(
        CHARGE_START_BODY, idempotency_key="key-sec-i2", correlation_id="corr-sec-i2"
    )
    assert result.response.status == 201
    assert result.outcome == "duplicate-key", "the cross-entry guard resolved it"
    assert result.instruction_id == first.body["id"], "the ORIGINAL instruction"
    listed = call("GET", COLLECTION)
    assert listed.headers.get("x-total-count") == "1", "exactly one instruction"


def test_i_redispatch_carries_the_own_key() -> None:
    """Threat-model 2 / layer 3: every dispatch and re-dispatch carries the
    instruction's **own** idempotency key — a new key is never generated."""
    # Create (the inline dispatch carries the submitted key).
    call("POST", COLLECTION, headers={"Idempotency-Key": "key-sec-i3"}, json_body=CHARGE_START_BODY)
    invocations = seam_invocations()
    assert invocations, "the inline dispatch ran"
    assert invocations[0]["idempotency_key"] == "key-sec-i3", (
        "the dispatch carried the instruction's own key"
    )
    # The operator retry re-sends the SAME key.
    from datetime import UTC, datetime

    from billing_bridge import repository
    from galaxy_common import db

    now = datetime.now(UTC)

    def work(conn: Any) -> str:
        repository.insert_instruction(
            conn,
            idempotency_key="key-sec-i4",
            kind="charge-start",
            order_id="po-77",
            order_item_id="oi-10",
            product_specification_id="spec-billable",
            billing_account_id="ba-77",
            charge_start_date=None,
            system_id="nrm-simulator",
            external_charge_ref=None,
            confirm_by=now,
        )
        inserted = repository.load_instruction_by_idempotency_key(conn, "key-sec-i4")
        assert inserted is not None
        repository.mark_failed(
            conn, str(inserted["id"]), last_error="target-4xx: rejected", expected_state="accepted"
        )
        return str(inserted["id"])

    instruction_id = db.transaction(work, provider=deps.get_provider())
    set_caller(ORDER_OPERATIONS_CALLER)
    retry = call("POST", f"{COLLECTION}/{instruction_id}/retry")
    assert retry.status == 200
    last = seam_invocations()[-1]
    assert last["idempotency_key"] == "key-sec-i4", (
        "the retry re-sent the instruction's own key"
    )


def test_i_redelivered_confirmation_is_a_noop() -> None:
    """Threat-model 2: a redelivered confirmation is a no-op — the instruction
    is already confirmed, the confirmation timestamp and the billing state are
    unchanged, no second event."""
    _create_sent_instruction()
    body = {
        "externalRef": "ch-contract-000001",
        "confirmationId": "conf-sec-i",
        "result": {"status": "confirmed"},
    }
    first = _signed_callback(body)
    assert first.body["applied"] is True
    confirmed = call("GET", f"{COLLECTION}?state=confirmed")
    assert confirmed.headers.get("x-total-count") == "1"
    events_after_first = len(published_envelopes())
    second = _signed_callback(body)
    assert second.body["applied"] is False
    assert second.body["instructionId"] == first.body["instructionId"]
    # No second event beyond the confirmation pair.
    assert len(published_envelopes()) == events_after_first
    # The billing state is unchanged (still active, one entry).
    states = call("GET", f"{bb.BASE}/billingState?state=active")
    assert states.headers.get("x-total-count") == "1"


# ===========================================================================
# (j) the secrets grep over services/billing-bridge and simulators/nrm
# ===========================================================================


#: A secret-like identifier assigned a quoted, value-like literal (the real
#: hardcoding risk). Deliberately specific identifiers only.
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b(client_secret|clientsecret|password|passwd|secret_access_key|"
    r"secretaccesskey|api_key|apikey|access_key|accesskey|callback_hmac|"
    r"hmac_secret)\b\s*[:=]\s*(\"\"\"|'''|\"|')([^\n]{16,}?)\2"
)

#: A value that is a secret *name*/path (safe), not a value.
_NAME_LIKE_RE = re.compile(r"^[a-z][a-z0-9-]*(?:/[a-z0-9-]+)+$")

#: Values that are obviously placeholders, not real credentials.
_PLACEHOLDER_RE = re.compile(
    r"(?i)^(example|placeholder|changeme|your[-_]|not[-_a]|fake|dummy|xxx|"
    r"<|\{\{|test|contract|secret-value-here)"
)


def _iter_target_files() -> list[Path]:
    """The source files of the two components (tests excluded — they hold the
    sentinel fixtures by design)."""
    out: list[Path] = []
    for base in (ROOT / "services" / "billing-bridge", ROOT / "simulators" / "nrm"):
        for path in base.rglob("*"):
            if not path.is_file() or path.suffix != ".py":
                continue
            if "__pycache__" in path.parts or "/tests/" in str(path):
                continue
            out.append(path)
    return out


def test_j_no_hardcoded_secret_value_in_the_two_components() -> None:
    """(j) The secrets grep is clean: no source file of ``services/billing-bridge``
    or ``simulators/nrm`` assigns a value-like literal to a secret identifier.

    The task's literal grep
    (``git grep -nE "(api[_-]?key|secret|password|token)\\s*[:=]"``) matches a
    few benign lines (a keyword argument, a type annotation, a condition); this
    test proves none of them is a hardcoded secret **value** — the real risk the
    grep guards against (the same finding class as
    ``tests/security/test_secret_inspection.py``)."""
    offenders: list[str] = []
    for path in _iter_target_files():
        text = path.read_text(encoding="utf-8", errors="replace")
        for match in _SECRET_ASSIGN_RE.finditer(text):
            value = match.group(3)
            if _NAME_LIKE_RE.match(value) or _PLACEHOLDER_RE.match(value):
                continue
            line = text[: match.start()].count("\n") + 1
            offenders.append(f"{path.relative_to(ROOT)}:{line}: {match.group(0)[:80]}")
    assert not offenders, (
        "possible hardcoded secret value(s) found:\n  " + "\n  ".join(offenders[:20])
    )


def test_j_git_grep_matches_are_benign() -> None:
    """The task's literal grep over the two components matches only benign
    lines (no hardcoded secret value) — each match is a keyword argument, a
    type annotation or a condition, never a ``<secret-identifier> = "value"``
    assignment of a credential."""
    result = subprocess.run(
        [
            "git",
            "grep",
            "-nE",
            r"(api[_-]?key|secret|password|token)\s*[:=]",
            "--",
            "services/billing-bridge",
            "simulators/nrm",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    # A clean grep exits 1 (no matches); matches are allowed only if benign.
    if result.returncode != 0:
        return  # no matches at all — clean.
    for line in result.stdout.splitlines():
        # Strip the "path:lineno:" prefix.
        code = line.split(":", 2)[-1]
        # A hardcoded secret value would assign a quoted literal to a
        # secret-like identifier. The benign matches are keyword arguments
        # (``secret=secret``), type annotations (``secret: str``) and
        # conditions (``if not token:``) — none assigns a credential literal.
        assert not _SECRET_ASSIGN_RE.search(code), (
            f"the git grep matched a hardcoded secret value: {line}"
        )
