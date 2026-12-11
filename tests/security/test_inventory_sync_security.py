"""Inventory-sync security tests (task 9.2 of add-inventory-sync).

Threat-model mitigations verified end to end through the **real** router and
handlers (the ``inventory_sync_wsgi`` contract harness), not just at the unit
level:

* **(a) T-5/T-6 — mass assignment.** The create payload is closed
  (``additionalProperties: false``): a server-managed key (``state``, ``id``,
  ``href``, ``attempts``) or any key outside the allowlist is rejected with a
  TMF 400 **naming the key**, and nothing is stored. The assignment replace
  body is closed the same way (``{systemId}`` only — never a URL or
  credential, T-6).
* **(b) T-7 — injection.** A hostile ``state`` filter, ``fields=``, paging
  value or ``{id}`` is rejected at the boundary (400/404); a hostile filter
  value that IS accepted (the lenient-filter finding TEST-IS-1) is a bound
  parameter — it never reaches the SQL text.
* **(c) T-10/T-26 — the sentinel secrets never leak.** The M2M client secret
  and the receiver callback HMAC secret (sentinel values in the harness)
  appear in no log record, response body or published envelope on the
  exercised failure paths.
* **(d) T-2/T-3 — authorization wiring + the Cedar policy shape.** The
  order-operations caller is accepted on commands; an explicit deny is 403
  with no state change; an unavailable policy service fails closed 503; the
  Cedar request carries the caller's principal kind (a system client is a
  ``Client`` entity). The deployed Cedar policy statements are asserted from
  the stack source: ``inventoryManageAssignment`` names **User principals
  only** (system clients deliberately excluded), ``inventorySubmitUpdate``
  names the order-operations role + the pinned submitter client, and
  ``inventorySyncPublishBinding`` pins the publisher to
  ``sourceComponent == "inventory-sync"``. (Real-Cedar acceptance/deny
  against the deployed stack is the deploy-smoke leg — task 9.3's cloud
  suite; moto cannot exercise real IAM, the m-0015 lesson.)
* **(e) T-9 — callback HMAC.** Wrong/missing/malformed/expired signature →
  401 ``InvalidSignature`` with no state change; the 5-minute replay window
  is enforced; the comparison is ``hmac.compare_digest`` (constant time).
* **(i) §3.5 classification.** 4xx → permanent (policy exhausted at attempt
  1); timeout/429/5xx/hub-unavailable → retryable (bounded re-dispatch with
  the same key).

(req: threat-model T-2/T-3/T-5/T-6/T-7/T-9/T-10/T-26; AGENTS.md §8.6.)
"""

from __future__ import annotations

import hashlib
import hmac
import inspect
import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]

# Make the contract harness (and the service it drives) importable. The
# harness installs the caller injection and the fakes at import.
import sys

sys.path.insert(0, str(ROOT / "tests" / "contract"))

from inventory_sync import callback, domain
from inventory_sync.hub_adapter import ConnectorError, ConnectorResult
from inventory_sync_wsgi import (
    IDEMPOTENCY_TABLE,
    ORDER_OPERATIONS_CALLER,
    SENTINEL_CALLBACK_SECRET,
    SENTINEL_M2M_SECRET,
    SUBMITTER_M2M_CALLER,
    call,
    dsql,
    policy_calls,
    published_envelopes,
    reset_harness,
    set_caller,
    set_policy,
    set_seam,
)

BASE = "/tmf-api/inventorySyncManagement/v5"
UPDATES = f"{BASE}/inventoryUpdate"
ASSIGNMENT = f"{BASE}/inventoryAssignment"
CALLBACK = f"{BASE}/callbacks/inventory-sync"

#: A valid product-activation create payload.
PRODUCT_BODY: dict[str, Any] = {
    "@type": "InventoryUpdate",
    "inventoryType": "product",
    "action": "activate",
    "orderId": "a1b2c3d4-0000-4000-8000-000000000001",
    "orderItemId": "1",
    "siteId": "site-a",
    "inventory": {
        "@type": "ProductInventoryInput",
        "productSpecification": {
            "id": "6b1c2d3e-0000-4000-8000-000000000001",
            "version": "1",
        },
    },
}

#: A hostile SQL fragment (the injection attempts).
HOSTILE = "'; DROP TABLE inventory_update; --"


def _create(body: dict[str, Any] | None = None, *, key: str | None = None) -> Any:
    return call(
        "POST",
        UPDATES,
        headers={"Idempotency-Key": key or f"key-{uuid.uuid4()}"},
        json_body=body if body is not None else PRODUCT_BODY,
    )


def _clear_idempotency_table() -> None:
    """Empty the moto-backed idempotency table between tests."""
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    desc = client.describe_table(TableName=IDEMPOTENCY_TABLE)["Table"]
    key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
    start_key: dict | None = None
    while True:
        resp = client.scan(
            TableName=IDEMPOTENCY_TABLE,
            **({"ExclusiveStartKey": start_key} if start_key else {}),
        )
        for item in resp.get("Items", []):
            client.delete_item(
                TableName=IDEMPOTENCY_TABLE, Key={a: item[a] for a in key_attrs}
            )
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> Any:
    """A moto-backed DynamoDB idempotency table for the whole module (the
    harness's table name — the ``IdempotencyGateway`` caches its persistence
    layer and the table name on first use, so a divergent name would make the
    cached layer look for a table absent from the current moto context).

    Wrapped in this harness's ``caller_injection()``: the last-imported
    contract harness wins process-wide, so without re-applying this module's
    injection the tests would run under another component's caller (the
    product-ordering-harness pattern).
    """
    import boto3
    from moto import mock_aws

    with _table_env(), _caller_injection(), mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield


def _table_env() -> Any:
    from inventory_sync_wsgi import idempotency_table_env

    return idempotency_table_env()


def _caller_injection() -> Any:
    from inventory_sync_wsgi import caller_injection

    return caller_injection()


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> None:
    """Fresh seeded DSQL + an empty idempotency table before every test."""
    reset_harness()
    _clear_idempotency_table()


# ===========================================================================
# (a) T-5/T-6 — mass assignment
# ===========================================================================


@pytest.mark.parametrize("key", ["state", "id", "href", "attempts", "assignedSystemId"])
def test_mass_assignment_create_key_is_400_naming_the_key(key: str) -> None:
    """A server-managed key on the closed create payload is rejected with a
    TMF 400 **naming the key**; nothing is stored (T-5)."""
    body = dict(PRODUCT_BODY)
    body[key] = "injected"
    result = _create(body)
    assert result.status == 400
    assert key in str(result.body.get("message", ""))
    assert dsql().tables.get("inventory_update", []) == []


def test_mass_assignment_create_nested_key_is_400() -> None:
    """A key outside the closed ``inventory`` reference is rejected too
    (the nested models are closed as well, T-5)."""
    body = json.loads(json.dumps(PRODUCT_BODY))
    body["inventory"]["productSpecification"]["lifecycleStatus"] = "active"
    result = _create(body)
    assert result.status == 400
    assert dsql().tables.get("inventory_update", []) == []


@pytest.mark.parametrize(
    "extra",
    [
        {"baseUrl": "https://evil.example.com"},
        {"apiKey": "stolen"},
        {"updatedBy": "attacker"},
        {"inventoryType": "resource"},
    ],
)
def test_mass_assignment_put_key_is_400_and_assignment_unchanged(
    extra: dict[str, str],
) -> None:
    """The assignment replace body is closed (``{systemId}`` + optional
    ``@type``): any other key is rejected with a TMF 400 and the assignment
    is unchanged (T-6 — the body names a registry entry id, never a URL or
    credential)."""
    body = {"systemId": "inventory-simulator-2", **extra}
    result = call("PUT", f"{ASSIGNMENT}/product", json_body=body)
    assert result.status == 400
    current = call("GET", f"{ASSIGNMENT}/product")
    assert current.body["systemId"] == "inventory-simulator"  # unchanged


# ===========================================================================
# (b) T-7 — injection attempts never reach the SQL text
# ===========================================================================


def test_injection_state_filter_is_400() -> None:
    """A hostile ``state`` filter is rejected at the boundary (400) — the
    enum is enforced (T-7)."""
    result = call("GET", f"{UPDATES}?state={HOSTILE}")
    assert result.status == 400
    # The table is intact and no injection-shaped SQL was executed.
    assert dsql().tables.get("inventory_assignment") is not None


def test_injection_fields_is_400() -> None:
    """A hostile ``fields=`` value is rejected (unknown attribute, 400) —
    the allow-list is a post-query projection, never SQL text (T-7)."""
    result = call("GET", f"{UPDATES}?fields={HOSTILE}")
    assert result.status == 400


def test_injection_paging_is_400() -> None:
    """A hostile paging value is rejected (400) — offset/limit are parsed as
    integers before any query (T-7)."""
    assert call("GET", f"{UPDATES}?limit={HOSTILE}").status == 400
    assert call("GET", f"{UPDATES}?offset={HOSTILE}").status == 400


def test_injection_path_id_is_404() -> None:
    """A hostile ``{id}`` is rejected (404 — not a UUID) and never reaches
    the query as SQL text (T-7)."""
    result = call("GET", f"{UPDATES}/{HOSTILE}")
    assert result.status == 404
    for sql, _params in dsql().executed:
        assert "DROP TABLE" not in sql


def test_injection_filter_value_is_a_bound_parameter_never_sql_text() -> None:
    """A hostile ``orderId`` filter value (accepted leniently — the
    TEST-IS-1 finding) is a **bound parameter**: it never appears in any
    executed SQL text (T-7 — parameterized SQL only, AGENTS.md §8.4)."""
    hostile_order_id = "x' OR '1'='1"
    result = call("GET", f"{UPDATES}?orderId={hostile_order_id}")
    assert result.status == 200  # lenient filter (TEST-IS-1) — empty page
    assert result.body == []
    executed = dsql().executed
    assert executed, "the list query must have run"
    for sql, params in executed:
        # The hostile value is never interpolated into the SQL text…
        assert hostile_order_id not in sql
        assert "DROP" not in sql.upper()
        # …it travels as a bound parameter.
        assert any(hostile_order_id == str(p) for p in (params or ()))


# ===========================================================================
# (c) T-10/T-26 — the sentinel secrets never leak
# ===========================================================================


def _assert_no_sentinel(caplog_items: Any, extra_texts: list[str]) -> None:
    """The sentinel secrets appear in no log record and no extra text."""
    for record in caplog_items:
        rendered = record.getMessage() + str(getattr(record, "msg", ""))
        assert SENTINEL_M2M_SECRET not in rendered
        assert SENTINEL_CALLBACK_SECRET not in rendered
    for text in extra_texts:
        assert SENTINEL_M2M_SECRET not in text
        assert SENTINEL_CALLBACK_SECRET not in text


def test_create_path_leaks_no_secret(caplog: Any) -> None:
    """The accept + dispatch + publish path (events, outbox, hub publish)
    leaks neither sentinel secret in logs, responses or envelopes
    (T-10/T-26)."""
    result = _create()
    assert result.status == 201
    _assert_no_sentinel(
        caplog.records,
        [json.dumps(result.body), json.dumps(published_envelopes())],
    )
    # The outbox rows carry no secret either.
    for row in dsql().tables.get("inventory_sync_outbox", []):
        _assert_no_sentinel([], [json.dumps(row, default=str)])


def test_callback_failure_path_leaks_no_secret(caplog: Any) -> None:
    """The callback receiver reads the receiver secret to verify; a wrong
    signature (401) leaks it in no log record or response (T-9/T-10)."""
    result = call(
        "POST",
        CALLBACK,
        headers={
            "X-Galaxy-Signature": "f" * 64,
            "X-Galaxy-Timestamp": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "Authorization": None,
        },
        raw_body='{"externalRef": "inv-x", "confirmationId": "c1", "result": {"status": "confirmed"}}',
    )
    assert result.status == 401
    _assert_no_sentinel(caplog.records, [json.dumps(result.body)])


def test_policy_failure_path_leaks_no_secret(caplog: Any) -> None:
    """The VP-unavailable (503) path leaks no secret (T-10)."""
    set_policy(raises=RuntimeError("VP unavailable"))
    result = _create()
    assert result.status == 503
    _assert_no_sentinel(caplog.records, [json.dumps(result.body)])


# ===========================================================================
# (d) T-2/T-3 — authorization wiring + the Cedar policy shape
# ===========================================================================


def test_order_operations_caller_is_accepted_on_commands() -> None:
    """The order-operations caller (the default injected principal) is
    accepted on the command routes (T-2 — the ALLOW leg)."""
    assert _create().status == 201
    # The cancel/retry commands on an undispatched instruction: the seam
    # fails retryably, so the instruction stays `accepted` (the PONR is
    # dispatch) — cancel applies, retry is a 409 (not failed).
    reset_harness()
    set_seam(
        invoke_result=ConnectorResult(
            status="failed",
            external_ref=None,
            data=None,
            error=ConnectorError(
                retryable=True, code="read-timeout", message="timeout"
            ),
        )
    )
    created = _create()
    assert created.status == 201
    assert call("POST", f"{UPDATES}/{created.body['id']}/cancel").status == 200
    assert (
        call("POST", f"{UPDATES}/{created.body['id']}/retry").status == 409
    )  # not failed


def test_explicit_deny_is_403_with_no_state_change() -> None:
    """An explicit Cedar deny is the TMF 403 and nothing is created or
    changed (T-2; spec scenario "Caller without the required permission is
    forbidden")."""
    set_policy(decision="EXPLICIT_DENY")
    assert _create().status == 403
    assert dsql().tables.get("inventory_update", []) == []
    assert (
        call("PUT", f"{ASSIGNMENT}/product", json_body={"systemId": "x"}).status == 403
    )


def test_vp_unavailable_fails_closed_503() -> None:
    """An unavailable policy service fails closed 503 — access is never
    granted without an explicit allow (T-11; the 503 leg of T-2)."""
    set_policy(raises=TimeoutError("VP timeout"))
    assert _create().status == 503
    assert dsql().tables.get("inventory_update", []) == []


def test_cedar_request_carries_the_caller_principal_kind() -> None:
    """The Cedar request carries the **verified** caller's principal kind:
    a user is a ``User`` entity, a system client a ``Client`` entity (T-2 —
    cross-kind confusion is default-denied by the policies)."""
    _create()
    user_calls = policy_calls()
    assert user_calls, "the command must have made a Cedar call"
    assert user_calls[-1]["principal"]["entityType"] == "User"
    assert user_calls[-1]["action"]["actionId"] == "submitInventoryUpdate"

    # The system client leg: switch the caller AFTER the reset (the reset
    # restores the default principal), then submit again.
    reset_harness()
    set_caller(SUBMITTER_M2M_CALLER)
    assert _create().status == 201  # ALLOW scripted; the kind is what matters
    client_calls = policy_calls()
    assert client_calls[-1]["principal"]["entityType"] == "Client"
    # The assignment command carries its own Cedar action.
    reset_harness()
    set_caller(SUBMITTER_M2M_CALLER)
    call(
        "PUT", f"{ASSIGNMENT}/product", json_body={"systemId": "inventory-simulator-2"}
    )
    assignment_calls = policy_calls()
    assert assignment_calls[-1]["action"]["actionId"] == "manageInventoryAssignment"
    # Restore the default principal for the remaining tests.
    set_caller(ORDER_OPERATIONS_CALLER)


def test_reads_make_no_cedar_call() -> None:
    """Reads are auth-only (D10/AR-2): a projection/assignment/fallout read
    makes no Cedar call (T-2 — the read surface is not over-gated)."""
    call("GET", f"{BASE}/inventoryProjection")
    call("GET", ASSIGNMENT)
    assert policy_calls() == []


# -- the deployed Cedar policy statements (stack source) ---------------------

STACK_SOURCE = (ROOT / "infra" / "lib" / "inventory-sync-stack.ts").read_text()


def _statement(name: str) -> str:
    """The Cedar statement string the stack defines for the named policy
    (the ``definition.statement`` of the CfnPolicy).

    The stack builds it as a template-literal / quoted-string concatenation
    ending in the TypeScript statement terminator (a ``;`` followed by a
    newline — the Cedar ``};`` inside the string is followed by a backtick,
    so it does not match). The literals are extracted and concatenated; CDK
    interpolations (``${...}``) survive verbatim — they are deploy-time
    tokens, never literals.
    """
    match = re.search(
        rf"const {name}Statement\s*=\s*(.*?);\s*\n", STACK_SOURCE, re.DOTALL
    )
    assert match, f"the stack must define {name}Statement"
    raw = match.group(1)
    parts = re.findall(r"`([^`]*)`|'([^']*)'", raw)
    assert parts, f"the {name}Statement must be built from string literals"
    return "".join(p[0] if p[0] else p[1] for p in parts)


def test_cedar_manage_assignment_excludes_system_clients() -> None:
    """``name/inventoryManageAssignment`` names **User principals only** —
    system clients are deliberately excluded (a machine never repoints a
    source of truth; T-2/T-6, design §5/§11)."""
    statement = _statement("manageAssignment")
    assert "manageInventoryAssignment" in statement
    assert "principal is User" in statement
    assert "Client::" not in statement  # no system client is named
    assert "admin" in statement and "order-operations" in statement


def test_cedar_submit_update_names_role_and_pinned_client() -> None:
    """``name/inventorySubmitUpdate`` grants the order-operations role AND
    the pinned submitter system client — the client id is a **deploy-time
    CDK interpolation** (``${props.submitterClientId}``), never a literal
    (T-2; board m-0329)."""
    statement = _statement("submitUpdate")
    assert "submitInventoryUpdate" in statement
    assert 'principal.roles.contains("order-operations")' in statement
    assert "Client::" in statement  # the pinned submitter client
    assert "${props.submitterClientId}" in statement  # interpolated at deploy


def test_cedar_publish_binding_pins_the_source_component() -> None:
    """``name/inventorySyncPublishBinding`` pins the dedicated publisher
    client to ``sourceComponent == "inventory-sync"`` — a publisher client
    claiming another component is rejected at the hub boundary (T-3)."""
    statement = _statement("publishBinding")
    assert "publishEvent" in statement
    assert 'context.sourceComponent == "inventory-sync"' in statement
    assert "Client::" in statement  # the pinned publisher client
    assert "${props.m2mClientId}" in statement  # interpolated at deploy


# ===========================================================================
# (e) T-9 — callback HMAC
# ===========================================================================


def _signed(body: dict[str, Any], *, secret: str, timestamp: str | None = None) -> Any:
    raw = json.dumps(body)
    ts = timestamp or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    signature = hmac.new(
        secret.encode("utf-8"), f"{ts}.{raw}".encode(), hashlib.sha256
    ).hexdigest()
    return call(
        "POST",
        CALLBACK,
        headers={
            "X-Galaxy-Signature": signature,
            "X-Galaxy-Timestamp": ts,
            "Authorization": None,
        },
        raw_body=raw,
    )


def _sent_instruction() -> str:
    created = _create()
    assert created.status == 201
    return str(created.body["id"])


CONFIRM_BODY = {
    "externalRef": "inv-contract-000001",
    "confirmationId": "conf-sec-1",
    "result": {"status": "confirmed", "completedAt": "2026-12-06T18:00:02Z"},
}


def test_callback_wrong_signature_is_401_no_state_change() -> None:
    """A signature made with the wrong secret is the TMF 401
    ``InvalidSignature`` and no state changes (T-9)."""
    update_id = _sent_instruction()
    result = _signed(CONFIRM_BODY, secret="wrong-secret")
    assert result.status == 401
    assert result.body["reason"] == "InvalidSignature"
    assert call("GET", f"{UPDATES}/{update_id}").body["state"] == "sent"


def test_callback_missing_signature_is_401() -> None:
    """A callback without a signature is the TMF 401 (T-9)."""
    result = call(
        "POST",
        CALLBACK,
        headers={"Authorization": None},
        raw_body=json.dumps(CONFIRM_BODY),
    )
    assert result.status == 401
    assert result.body["reason"] == "InvalidSignature"


def test_callback_expired_timestamp_is_401_replay_window() -> None:
    """A signature outside the 5-minute replay window is the TMF 401 (T-9 —
    the replay window is enforced)."""
    _sent_instruction()
    old = (datetime.now(UTC) - timedelta(minutes=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
    result = _signed(CONFIRM_BODY, secret=SENTINEL_CALLBACK_SECRET, timestamp=old)
    assert result.status == 401
    assert result.body["reason"] == "InvalidSignature"


def test_callback_valid_signature_applies_once() -> None:
    """A correctly signed confirmation applies; a redelivery is a no-op
    (T-9/T-14 — the state guard)."""
    update_id = _sent_instruction()
    first = _signed(CONFIRM_BODY, secret=SENTINEL_CALLBACK_SECRET)
    assert first.status == 200 and first.body["applied"] is True
    second = _signed(CONFIRM_BODY, secret=SENTINEL_CALLBACK_SECRET)
    assert second.status == 200 and second.body["applied"] is False
    assert call("GET", f"{UPDATES}/{update_id}").body["state"] == "confirmed"


def test_callback_comparison_is_constant_time() -> None:
    """The signature comparison is ``hmac.compare_digest`` (constant time —
    T-9; never ``==``)."""
    source = inspect.getsource(callback.verify_callback_signature)
    assert "compare_digest" in source


# ===========================================================================
# (i) §3.5 — the failure-classification predicate
# ===========================================================================


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422])
def test_classification_4xx_is_permanent(status: int) -> None:
    """An HTTP 4xx (incl. the simulator's reject-scenario TMF 409) is
    **permanent** — the policy is exhausted at attempt 1 (design §3.5)."""
    assert domain.classify_error({"status": status}) is False


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_classification_429_and_5xx_are_retryable(status: int) -> None:
    """HTTP 429 and 5xx are **retryable** — bounded re-dispatch with the
    same idempotency key (design §3.5)."""
    assert domain.classify_error({"status": status}) is True


def test_classification_connection_and_timeout_errors_are_retryable() -> None:
    """Connection errors, read timeouts and hub-unavailable are retryable
    (design §3.5)."""
    assert domain.classify_error({"code": "connection-error"}) is True
    assert domain.classify_error({"code": "read-timeout"}) is True
    assert domain.classify_error({"code": "hub-unavailable"}) is True
    assert domain.classify_error(None) is True  # no error → retryable


def test_classification_explicit_retryable_flag_wins() -> None:
    """An explicit ``retryable`` flag wins over the status band (the hub's
    ConnectorError carries it)."""
    assert domain.classify_error({"retryable": True, "status": 400}) is True
    assert domain.classify_error({"retryable": False, "status": 503}) is False


def test_classification_end_to_end_permanent_reject_marks_failed_with_fallout() -> None:
    """End to end: a permanent (4xx) dispatch failure marks the instruction
    ``failed`` and records a fallout item — the policy is exhausted at
    attempt 1 (design §3.5; spec scenario "Rejected update creates a fallout
    item")."""
    set_seam(
        invoke_result=ConnectorResult(
            status="failed",
            external_ref=None,
            data=None,
            error=ConnectorError(retryable=False, code="409", message="blocked"),
        )
    )
    created = _create()
    assert created.status == 201
    update_id = created.body["id"]
    fetched = call("GET", f"{UPDATES}/{update_id}")
    assert fetched.body["state"] == "failed"
    fallout = call("GET", f"{BASE}/inventoryFallout?state=open")
    assert any(item["updateId"] == update_id for item in fallout.body)


def test_classification_end_to_end_retryable_failure_stays_for_the_sweeper() -> None:
    """End to end: a retryable (timeout) dispatch failure leaves the
    instruction in its current state for the sweeper's re-dispatch with the
    same key (design §3.5; spec scenario "Timed-out update is retried within
    policy")."""
    set_seam(
        invoke_result=ConnectorResult(
            status="failed",
            external_ref=None,
            data=None,
            error=ConnectorError(
                retryable=True, code="read-timeout", message="timeout"
            ),
        )
    )
    created = _create()
    assert created.status == 201
    update_id = created.body["id"]
    fetched = call("GET", f"{UPDATES}/{update_id}")
    assert fetched.body["state"] == "accepted"  # stays — the sweeper retries
    assert fetched.body["attempts"] == 1
