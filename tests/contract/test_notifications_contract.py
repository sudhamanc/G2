"""Contract test: the notifications API vs contracts/openapi/notifications.yaml.

Task 9.1 of add-notification-service. Schemathesis drives the real
``notifications.router.handler`` (via the WSGI adapter in
``notifications_wsgi.py``) with generated requests and validates every
response against the OpenAPI contract: status-code conformance, content type,
TMF ``Error`` bodies, the ``NotificationRule`` / ``Notification`` /
``NotificationUnreadCount`` / ``NotificationDelivery`` /
``NotificationUnresolvedResolution`` / ``DeadlineSweepTriggerResult`` resource
schemas, the TMF630 conventions (``offset``/``limit`` paging with
``X-Total-Count`` / ``X-Result-Count``, ``fields=`` selection, the required
``Idempotency-Key`` on the four commands) and the closed command payloads
(``additionalProperties: false`` — V-6, the TEST-AIR-2 lesson).

The harness runs a **healthy admin** configuration (see
``notifications_wsgi.py``): a verified admin caller is injected in place of
JWT verification and the policy client returns ``ALLOW`` by default. The paths
that are therefore **unreachable in this harness** — and covered by the unit
and security suites instead — are:

- **401** (tampered / expired / wrong-audience tokens): the harness answers a
  *missing* bearer token with the TMF 401 ``MissingToken`` (the deployed
  behaviour, exercised here and in the explicit shape test below), but the
  token's content is not verified. ``packages/py-common/tests/test_auth.py``
  and ``test_handler.py`` cover the rest;
  ``services/notifications/tests/test_router.py``
  (``test_unauthenticated_request_is_refused_tmf_shape_no_data``) covers the
  router wiring;
- **403 / 503** (policy deny / policy service unavailable): the explicit
  shape tests below script the policy fake (``set_policy``) and assert the
  TMF shapes through the real router; the **real-Cedar** verification of the
  deployed policy set is deploy-gated (the notifications Identity policies
  land with task 8.2) — ``tests/security/test_notifications_security.py``
  carries the scripted-decision legs now and the real-Cedar leg after deploy;
- **owner scoping across users**: the harness caller is switchable
  (``set_caller``); the cross-user legs are the security suite (V-1/V-2) and
  the real-AWS integration suite (task 9.3, post-deploy).

The explicit (non-Schemathesis) tests below pin the deterministic shapes the
generated cases cannot guarantee: every error status (400/401/403/404/409/
429/503), the closed command payloads (V-6: unknown/null attribute → 400),
the required ``Idempotency-Key`` (``MissingIdempotencyKey``) and its replay,
the 404-indistinguishability scenario (V-6), the paging headers, ``fields=``
allow-lists and the merge-patch content type. Each maps to a spec-delta
scenario or a threat-model mitigation (see factory/test-report.md).

Run (from the repository root; schemathesis is provided ephemerally so the
committed lockfiles stay untouched)::

    uv run --with schemathesis pytest tests/contract/test_notifications_contract.py -q

After the dev deployment (task 11.1) the same contract can be exercised
against the deployed endpoint::

    uv run --with schemathesis schemathesis run contracts/openapi/notifications.yaml \
        --url "$(node -e 'const o=require("./infra/cdk-outputs.dev.json");console.log(o["Galaxy-dev-Notifications"]["ApiEndpoint"])')" \
        --checks all --header "Authorization=Bearer $TOKEN"
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any

import pytest

schemathesis = pytest.importorskip(
    "schemathesis",
    reason="contract tests need schemathesis: uv run --with schemathesis pytest tests/contract",
)

from hypothesis import settings as _hypothesis_settings
from notifications_wsgi import (
    ADMIN_CALLER,
    DELIVERY_FAILED_ID,
    DELIVERY_PENDING_ID,
    DELIVERY_SENT_ID,
    FOREIGN_ID,
    IDEMPOTENCY_TABLE,
    NO_ROLE_CALLER,
    NOTIF_1_ID,
    RULE_ID,
    app,
    call,
    caller_injection,
    dedupe_client,
    dsql,
    idempotency_table_env,
    reset_harness,
    set_caller,
    set_policy,
    sweep_invoker,
    transport,
)
from schemathesis.pytest import parametrize
from schemathesis.specs.openapi.checks import (
    ignored_auth,
    positive_data_acceptance,
    unsupported_method,
)

# test-4 (identity precedent) — deterministic case generation. Schemathesis
# drives hypothesis; with a random seed the generated cases (and therefore
# which checks fire) change on every run, which made the suite a flaky gate.
# derandomize derives the seed from the test id, database=None stops replaying
# stale stored examples, and deadline=None keeps slow generated cases from
# tripping hypothesis's timer.
_hypothesis_settings.register_profile(
    "galaxy-contract",
    derandomize=True,
    database=None,
    deadline=None,
)
_hypothesis_settings.load_profile("galaxy-contract")

BASE = "/tmf-api/notificationManagement/v1"
NOTIFICATION_RULES = f"{BASE}/notificationRule"
NOTIFICATIONS = f"{BASE}/notification"
UNREAD_COUNT = f"{BASE}/notification/unreadCount"
DELIVERIES = f"{BASE}/notificationDelivery"
UNRESOLVED = f"{BASE}/notificationUnresolvedResolution"
DEADLINE_SWEEP = f"{BASE}/deadlineSweep"

#: A valid rule-create payload (the contract's jeopardy example).
RULE_BODY: dict[str, Any] = {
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
    "enabled": True,
}


def _clear_idempotency_table() -> None:
    """Empty the moto-backed idempotency table between tests.

    The idempotency gateway keys its records on the effective key (handler +
    principal + hash of the ``Idempotency-Key`` value). Without this reset a
    key generated for one operation can replay another operation's stored
    response, so one operation's result leaks into another's.
    """
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    table = os.environ["IDEMPOTENCY_TABLE_NAME"]
    # delete_item requires only the key-schema attributes, not the whole scanned
    # item. Read the key schema once and project each item onto it.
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
def _moto_idempotency_table() -> None:
    """A moto-backed DynamoDB idempotency table for the whole module.

    Every command (the four create/patch/resend/sweep operations) carries the
    contract-required ``Idempotency-Key`` header, so the idempotency gateway
    persists its records here. The table name is module-private
    (``galaxy-idempotency-notifications-contract``, the harness constant) and
    isolated from the other harnesses'; the env var is restored on teardown so
    the other contract modules keep their own configuration.
    """
    import boto3
    from moto import mock_aws

    global _moto_idempotency_active
    with idempotency_table_env(), mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        _moto_idempotency_active = True
        try:
            yield
        finally:
            _moto_idempotency_active = False


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> None:
    """Fresh seeded DSQL + an empty idempotency table before every test.

    Each parametrized test is one operation; giving it a clean inventory and
    an empty idempotency store removes the cross-operation state that made the
    suite's failures depend on run order.
    """
    reset_harness()
    _clear_idempotency_table()


@pytest.fixture(autouse=True)
def _active_caller_injection() -> Any:
    """Re-apply the notifications caller injection for this test.

    The m-0200 lesson: every contract harness replaces
    ``galaxy_common.handler.authenticate`` with its own fake, and the
    **last-imported** harness wins process-wide. In a combined
    ``pytest tests/contract -k notifications`` run another component's harness
    may be imported after this one, so without re-applying the notifications
    injection the tests would run under another component's injected principal
    (the owner scoping would see the wrong caller). This fixture re-applies
    the notifications injection for the wrapped test and restores the previous
    one afterwards.
    """
    with caller_injection():
        yield


#: True only while this module's moto-backed idempotency table is active. The
#: ``before_call`` hook below is registered globally (Schemathesis hooks are
#: process-wide), so it also fires for the other contract test modules, which
#: have their own table configuration; the flag keeps the hook a no-op there
#: instead of letting boto3 reach real AWS or clear their store.
_moto_idempotency_active = False


@schemathesis.hook
def before_call(ctx: object, case: object, **_kwargs: object) -> None:
    """Empty the idempotency store before every generated case.

    The function-scoped fixture above resets state once per *operation*, but
    Schemathesis drives Hypothesis, which runs many generated cases inside
    that one test. A negative case derived from a positive one inherits its
    ``Idempotency-Key``; without a per-case reset the gateway replays the
    stored result for the invalid body, tripping ST201 even though the handler
    correctly rejects it. Clearing the store per case makes every generated
    case evaluate independently, which is what a conformance suite needs —
    idempotency replay semantics are covered by the explicit tests below and
    the unit tests, not here.

    Gated on ``_moto_idempotency_active``: the hook is global, so it also
    fires for the other contract test modules, which have no moto mock under
    this module's table name.
    """
    if not _moto_idempotency_active:
        return
    _clear_idempotency_table()


# The harness serves the contract at /openapi.json (see notifications_wsgi.py);
# from_wsgi loads the spec through the app itself.
schema = schemathesis.openapi.from_wsgi("/openapi.json", app)


@parametrize(notifications=schema)
def test_notifications_api_conforms_to_contract(case) -> None:
    """Every generated request must answer per the contract.

    Schemathesis validates status-code conformance, content type, the TMF
    ``Error`` schema on failure responses, and the resource schemas
    (``NotificationRule``, ``Notification``, ``NotificationUnreadCount``,
    ``NotificationDelivery``, ``NotificationUnresolvedResolution``,
    ``DeadlineSweepTriggerResult``) on success responses — including the
    paging headers (``X-Total-Count`` / ``X-Result-Count``) and the closed
    command payloads (``additionalProperties: false`` — V-6: a generated
    unknown key must be answered with a declared status, never silently
    applied).

    ``unsupported_method`` is excluded: it enforces the RFC convention
    (405 + ``Allow`` header) for undeclared methods, but this platform's
    method gating lives at the router, which answers a TMF-shaped 404 for
    undeclared methods on a known route family (asserted in
    ``services/notifications/tests/test_router.py``
    (``test_wrong_method_on_a_known_resource_is_a_404``)).

    ``ignored_auth`` is excluded: it flags an API that answers 200 to an
    obviously invalid generated token. The harness injects a verified caller
    and deliberately does not verify the token's content (JWT verification is
    proven in ``packages/py-common/tests/test_auth.py``); a *missing* bearer
    token is still answered with the TMF 401 ``MissingToken`` (the deployed
    behaviour), so the negative-auth path is exercised — only the
    "accepts a garbage token" heuristic is unreachable here by design.

    ``positive_data_acceptance`` (ST202) is excluded for **every** operation
    (the project-management precedent): its premise — every schema-valid
    request is accepted — does not hold for this API. (1) The lookup
    operations take a generated ``{id}`` that references no seeded record, and
    the handler correctly answers a TMF 404 (no reference is ever invented);
    (2) ``fields=`` is a free-form string whose allow-list the handler
    enforces (an unknown attribute is a correct 400); (3) the command payloads
    are closed and domain-validated — a schema-valid body can still collide
    with the seeded rule's natural key (correct 409 ``AlreadyExists``) or fail
    a cross-field rule (correct 400). The referential and domain validation is
    covered by the explicit tests below and ``services/notifications/tests/``.
    """
    case.call_and_validate(
        excluded_checks=[unsupported_method, ignored_auth, positive_data_acceptance]
    )


# ===========================================================================
# Explicit shape tests — the deterministic pins the generated cases cannot
# guarantee (each maps to a spec scenario or threat-model mitigation).
# ===========================================================================


def _assert_tmf_error(result: object, status: int) -> None:
    assert result.status == status, (  # type: ignore[attr-defined]
        f"expected {status}, got {result.status}: {result.body}"  # type: ignore[attr-defined]
    )
    assert isinstance(result.body, dict)
    assert result.body.get("code"), "TMF Error.code must be non-empty"  # type: ignore[attr-defined]
    assert result.body.get("reason"), "TMF Error.reason must be non-empty"  # type: ignore[attr-defined]


# --- The contracted operation set -------------------------------------------

_SPEC_PATH = (
    Path(__file__).resolve().parents[2]
    / "contracts"
    / "openapi"
    / "notifications.yaml"
)


def test_exactly_twelve_contracted_operations() -> None:
    """The contract exposes exactly the twelve operations (the router
    dispatch table matches one-to-one — task 4.1's route table)."""
    import yaml

    spec = yaml.safe_load(_SPEC_PATH.read_text())
    operations = {
        operation_id
        for path_item in spec["paths"].values()
        for method, operation in path_item.items()
        if method in ("get", "post", "patch", "put", "delete")
        and isinstance(operation, dict)
        and (operation_id := operation.get("operationId"))
    }
    assert operations == {
        "listNotificationRule",
        "createNotificationRule",
        "retrieveNotificationRule",
        "updateNotificationRule",
        "listNotification",
        "retrieveNotificationUnreadCount",
        "retrieveNotification",
        "markNotificationRead",
        "listNotificationDelivery",
        "resendNotificationDelivery",
        "listNotificationUnresolvedResolution",
        "triggerDeadlineSweep",
    }


# --- 401: every auth family, TMF shape, no data ------------------------------


@pytest.mark.parametrize(
    "path",
    [NOTIFICATION_RULES, NOTIFICATIONS, UNREAD_COUNT, DELIVERIES, UNRESOLVED],
)
def test_unauthenticated_request_is_rejected_with_tmf_401(path: str) -> None:
    """A request with no bearer token is a TMF-shaped 401 on every auth
    family (the contract's 401 response; no resource data disclosed)."""
    result = call("GET", path, headers={"Authorization": None})
    _assert_tmf_error(result, 401)
    assert "Jeopardy" not in str(result.body)


# --- 400: closed payloads (V-6, the TEST-AIR-2 lesson) -----------------------


def test_create_with_unknown_attribute_is_rejected_naming_it() -> None:
    """V-6: the create payload is closed — an unknown attribute is a TMF 400
    naming the key, never silently dropped, and no rule is stored."""
    body = dict(RULE_BODY)
    body["name"] = "closed-payload-probe"
    body["recipientRoster"] = ["pm-1"]  # mass-assignment style unknown key
    result = call(
        "POST",
        NOTIFICATION_RULES,
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json_body=body,
    )
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "UnknownAttribute"  # type: ignore[index]
    assert "recipientRoster" in result.body["message"]  # type: ignore[index]
    assert not any(
        row["name"] == "closed-payload-probe"
        for row in dsql().tables.get("notification_rule", [])
    )


def test_create_with_null_where_forbidden_is_rejected() -> None:
    """V-6: a null where the closed model forbids one is a 400, never
    silently defaulted (the TEST-AIR-2 lesson)."""
    body = dict(RULE_BODY)
    body["name"] = "null-probe"
    body["severity"] = None  # required string — null is not a default-able field
    result = call(
        "POST",
        NOTIFICATION_RULES,
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json_body=body,
    )
    _assert_tmf_error(result, 400)
    assert not any(
        row["name"] == "null-probe"
        for row in dsql().tables.get("notification_rule", [])
    )


def test_invalid_rule_is_rejected_with_a_tmf_error() -> None:
    """Spec scenario "Invalid rule is rejected with a TMF error": an unknown
    channel value is a 400 with non-empty ``code``/``reason`` and no rule is
    stored."""
    body = dict(RULE_BODY)
    body["name"] = "invalid-channel-probe"
    body["channels"] = ["in-app", "sms"]
    result = call(
        "POST",
        NOTIFICATION_RULES,
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json_body=body,
    )
    _assert_tmf_error(result, 400)
    assert not any(
        row["name"] == "invalid-channel-probe"
        for row in dsql().tables.get("notification_rule", [])
    )


def test_command_without_idempotency_key_is_400() -> None:
    """The four commands require the ``Idempotency-Key`` header (reason
    ``MissingIdempotencyKey``, AGENTS.md §8.2); mark-read deliberately does
    NOT (idempotent-by-state — the contract carries no key on it)."""
    commands: list[tuple[str, str, Any]] = [
        ("POST", NOTIFICATION_RULES, dict(RULE_BODY)),
        ("PATCH", f"{NOTIFICATION_RULES}/{RULE_ID}", {"enabled": False}),
        ("POST", f"{DELIVERIES}/{DELIVERY_FAILED_ID}/resend", None),
        ("POST", DEADLINE_SWEEP, None),
    ]
    for method, path, body in commands:
        result = call(method, path, json_body=body)
        _assert_tmf_error(result, 400)
        assert result.body["reason"] == "MissingIdempotencyKey"  # type: ignore[index]
    # The mark-read op carries no Idempotency-Key requirement.
    mark = call("POST", f"{NOTIFICATIONS}/{NOTIF_1_ID}/read")
    assert mark.status == 200


# --- Idempotency replay (spec scenario) --------------------------------------


def test_rule_creation_is_idempotent_under_idempotency_key() -> None:
    """Spec scenario "Rule creation is idempotent under Idempotency-Key": the
    re-submission carries the original rule ``id`` and no second rule exists
    in the collection."""
    body = dict(RULE_BODY)
    body["name"] = "idempotency-probe"
    key = str(uuid.uuid4())
    first = call(
        "POST", NOTIFICATION_RULES, headers={"Idempotency-Key": key}, json_body=body
    )
    assert first.status == 201
    original_id = first.body["id"]  # type: ignore[index]

    second = call(
        "POST", NOTIFICATION_RULES, headers={"Idempotency-Key": key}, json_body=body
    )
    assert second.status == 201
    assert second.body["id"] == original_id  # type: ignore[index]

    stored = [
        row
        for row in dsql().tables.get("notification_rule", [])
        if row["name"] == "idempotency-probe"
    ]
    assert len(stored) == 1  # no second rule


def test_duplicate_name_is_a_409_already_exists() -> None:
    """The functional no-duplicate guarantee: a create whose ``name`` already
    exists is a 409 ``AlreadyExists`` naming the existing rule — never a
    second rule (the contract's Conflict response)."""
    body = dict(RULE_BODY)  # name = jeopardy-project-pm (the seeded rule)
    result = call(
        "POST",
        NOTIFICATION_RULES,
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json_body=body,
    )
    _assert_tmf_error(result, 409)
    assert result.body["reason"] == "AlreadyExists"  # type: ignore[index]
    assert sum(
        1
        for row in dsql().tables.get("notification_rule", [])
        if row["name"] == "jeopardy-project-pm"
    ) == 1


# --- 403 / 503: the scripted policy legs (spec scenario) ----------------------


def test_unauthorized_rule_management_is_forbidden() -> None:
    """Spec scenario "Unauthorized rule management is forbidden": an
    authenticated caller without the policy gets a TMF-shaped 403 and no rule
    is stored."""
    set_policy(decision="EXPLICIT_DENY")
    set_caller(NO_ROLE_CALLER)
    body = dict(RULE_BODY)
    body["name"] = "forbidden-probe"
    result = call(
        "POST",
        NOTIFICATION_RULES,
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json_body=body,
    )
    _assert_tmf_error(result, 403)
    assert not any(
        row["name"] == "forbidden-probe"
        for row in dsql().tables.get("notification_rule", [])
    )


def test_policy_unavailable_fails_closed_503() -> None:
    """A policy outage is a TMF-shaped 503 ``PolicyServiceUnavailable`` —
    fail closed, never 403, never open (the contract's ServiceUnavailable
    example)."""
    set_policy(raises=RuntimeError("VP unavailable"))
    body = dict(RULE_BODY)
    body["name"] = "outage-probe"
    result = call(
        "POST",
        NOTIFICATION_RULES,
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json_body=body,
    )
    _assert_tmf_error(result, 503)
    assert result.body["reason"] == "PolicyServiceUnavailable"  # type: ignore[index]
    assert not any(
        row["name"] == "outage-probe"
        for row in dsql().tables.get("notification_rule", [])
    )


# --- 404 indistinguishability (V-6, spec scenario) ----------------------------


def test_foreign_notification_id_is_indistinguishable_from_missing() -> None:
    """Spec scenario "Reading another user's notification is forbidden" +
    V-6: another user's notification id answers a TMF 404 whose body is
    **byte-identical** to a genuinely missing id's — the response discloses
    neither existence nor data across users."""
    foreign = call("GET", f"{NOTIFICATIONS}/{FOREIGN_ID}")
    missing = call("GET", f"{NOTIFICATIONS}/{uuid.uuid4()}")
    _assert_tmf_error(foreign, 404)
    _assert_tmf_error(missing, 404)
    assert foreign.body == missing.body
    assert "Jeopardy" not in str(foreign.body)
    # Mark-read on a foreign id: 404, nothing marked.
    marked = call("POST", f"{NOTIFICATIONS}/{FOREIGN_ID}/read")
    _assert_tmf_error(marked, 404)


# --- Paging headers + fields allow-list (TMF630 conventions) ------------------


def test_collection_retrieval_carries_paging_headers() -> None:
    result = call("GET", f"{NOTIFICATIONS}?limit=1")
    assert result.status == 200
    assert result.headers["x-total-count"] == "3"  # the caller's in-app rows
    assert result.headers["x-result-count"] == "1"
    rules = call("GET", NOTIFICATION_RULES)
    assert rules.status == 200
    assert rules.headers["x-total-count"] == "1"
    assert rules.headers["x-result-count"] == "1"


def test_fields_selection_and_unknown_attribute() -> None:
    """``fields=`` is a post-query projection with a per-resource allow-list:
    a known selection projects (identity + required attributes always kept);
    an unknown attribute is a 400 ``InvalidFieldSelection`` — selection never
    reaches SQL."""
    result = call("GET", f"{NOTIFICATIONS}?fields=title,state")
    assert result.status == 200
    item = result.body[0]  # type: ignore[index]
    assert "title" in item and "state" in item
    assert "id" in item and "@type" in item  # identity fields always kept

    bad = call("GET", f"{NOTIFICATIONS}?fields=recipientEmail")
    _assert_tmf_error(bad, 400)
    assert bad.body["reason"] == "InvalidFieldSelection"  # type: ignore[index]


# --- Merge-patch (spec scenario: rule update without a deploy) ----------------


def test_patch_uses_merge_patch_content_type() -> None:
    """The contract's PATCH request body is ``application/merge-patch+json``
    — the update applies and returns the updated rule."""
    result = call(
        "PATCH",
        f"{NOTIFICATION_RULES}/{RULE_ID}",
        headers={
            "Idempotency-Key": str(uuid.uuid4()),
            "Content-Type": "application/merge-patch+json",
        },
        json_body={"channels": ["in-app", "email"]},
        content_type="application/merge-patch+json",
    )
    assert result.status == 200
    assert result.body["channels"] == ["in-app", "email"]  # type: ignore[index]


def test_patch_non_patchable_key_is_rejected_naming_it() -> None:
    """``name``/``category``/``triggerKind`` are not patchable (replace-don't-
    morph, T-2): a patch carrying one is a 400 naming the key."""
    for key in ("name", "category", "triggerKind"):
        result = call(
            "PATCH",
            f"{NOTIFICATION_RULES}/{RULE_ID}",
            headers={"Idempotency-Key": str(uuid.uuid4())},
            json_body={key: "morphed"},
        )
        _assert_tmf_error(result, 400)
        assert key in str(result.body.get("message", "")) or key in str(
            result.body.get("reason", "")
        )


# --- The ops surface: resend state guards + the sweep overlap guard -----------


def test_resend_state_guards_are_409() -> None:
    """A ``sent`` record is 409 ``AlreadySent``; a ``pending`` record is 409
    ``NotResendable``; an unknown id is 404 (the contract's Conflict +
    NotFound responses)."""
    sent = call(
        "POST",
        f"{DELIVERIES}/{DELIVERY_SENT_ID}/resend",
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    _assert_tmf_error(sent, 409)
    assert sent.body["reason"] == "AlreadySent"  # type: ignore[index]

    pending = call(
        "POST",
        f"{DELIVERIES}/{DELIVERY_PENDING_ID}/resend",
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    _assert_tmf_error(pending, 409)
    assert pending.body["reason"] == "NotResendable"  # type: ignore[index]

    missing = call(
        "POST",
        f"{DELIVERIES}/{uuid.uuid4()}/resend",
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    _assert_tmf_error(missing, 404)


def test_resend_succeeds_with_audited_attempt() -> None:
    """Spec scenario "Operations resends a failed delivery": with the
    transport working, the resend answers 200 with state ``sent`` and the
    audited ``kind: resend`` attempt row carries the operator and time."""
    transport().fail = False
    result = call(
        "POST",
        f"{DELIVERIES}/{DELIVERY_FAILED_ID}/resend",
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert result.status == 200
    body = result.body
    assert body["state"] == "sent"  # type: ignore[index]
    resend_attempts = [
        attempt for attempt in body["attempts"] if attempt["kind"] == "resend"  # type: ignore[index]
    ]
    assert len(resend_attempts) == 1
    assert resend_attempts[0]["operatorUserId"] == ADMIN_CALLER.subject  # type: ignore[index]
    assert resend_attempts[0]["createdAt"]  # the audit time
    assert transport().sends, "the transport was exercised"


def test_sweep_trigger_accepted_and_overlap_guard() -> None:
    """The on-demand trigger answers 202 ``accepted`` and async-invokes the
    sweep function; while a run is in flight (the run-lock item present) it
    answers a TMF-shaped 429 ``SweepAlreadyRunning``."""
    accepted = call(
        "POST", DEADLINE_SWEEP, headers={"Idempotency-Key": str(uuid.uuid4())}
    )
    assert accepted.status == 202
    assert accepted.body == {"@type": "DeadlineSweepTriggerResult", "status": "accepted"}  # type: ignore[index]
    assert len(sweep_invoker().invocations) == 1
    assert sweep_invoker().invocations[0]["InvocationType"] == "Event"  # type: ignore[index]

    # Arm the run lock → the next trigger is the overlap guard.
    dedupe_client().Table("galaxy-notifications-run-lock").put_item(
        Item={"lock_id": "sweep-run-lock"},
        ConditionExpression="attribute_not_exists(lock_id)",
    )
    overlap = call(
        "POST", DEADLINE_SWEEP, headers={"Idempotency-Key": str(uuid.uuid4())}
    )
    _assert_tmf_error(overlap, 429)
    assert overlap.body["reason"] == "SweepAlreadyRunning"  # type: ignore[index]


# --- The correlation-id substitution rule (m-0139) ----------------------------


def test_malformed_correlation_id_is_substituted_never_echoed() -> None:
    """A malformed ``X-Correlation-Id`` is substituted with a fresh one — the
    raw value is never echoed back (m-0139)."""
    result = call(
        "GET", NOTIFICATIONS, headers={"X-Correlation-Id": "not a correlation id!!"}
    )
    assert result.status == 200
    echoed = result.headers.get("x-correlation-id", "")
    assert echoed, "every response carries the correlation header"
    assert echoed != "not a correlation id!!"
    # A well-formed id round-trips.
    good = str(uuid.uuid4())
    result2 = call("GET", NOTIFICATIONS, headers={"X-Correlation-Id": good})
    assert result2.headers.get("x-correlation-id") == good


# --- The malformed-id posture (platform precedent) ----------------------------


def test_event_rule_response_omits_null_sweep_window_days() -> None:
    """DEFECT pin (major, owner backend-developer — see factory/test-report.md):
    the contract's ``NotificationRule.sweepWindowDays`` is ``type: integer``
    (null is NOT valid) and documented "must be absent for event-triggered
    rules" — but ``rules.rule_to_response`` emits ``"sweepWindowDays": null``
    for every event-triggered rule (5 of the 6 seed rules), so every
    event-rule response violates the schema (Schemathesis ST301 on
    ``GET /notificationRule``). Expected: the field is **omitted** when null.
    This test is the honest pin — it stays red until the implementation
    omits the null field."""
    result = call("GET", NOTIFICATION_RULES)
    assert result.status == 200
    for rule in result.body:
        assert rule["triggerKind"] == "event"
        assert "sweepWindowDays" not in rule or rule["sweepWindowDays"] is not None, (
            f"event rule '{rule['name']}' emits a null sweepWindowDays — the "
            "contract schema forbids null (integer only) and requires absence"
        )


def test_malformed_id_is_404_before_any_query() -> None:
    """A malformed ``{id}`` is answered TMF 404 **before** any query (the
    router matches UUID path segments; the platform-wide posture —
    product-catalog/service-catalog contracts pin "unknown or non-UUID id →
    404"). NOTE: the notifications contract's BadRequest prose lists
    "non-UUID path segment" among the 400 examples — a prose inconsistency
    with the delivered router and the platform precedent (raised as a minor
    defect; the delivered 404 is pinned here)."""
    before = len(dsql().executed)
    result = call("GET", f"{NOTIFICATION_RULES}/not-a-uuid")
    _assert_tmf_error(result, 404)
    assert len(dsql().executed) == before, "no query runs for a malformed id"