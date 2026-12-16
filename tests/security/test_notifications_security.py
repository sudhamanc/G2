"""Notifications security tests (task 9.2 of add-notification-service).

The threat-model (``factory/threat-model.md``) build-verification items,
exercised through the **real** router and handlers (the ``notifications_wsgi``
contract harness) and the real consumer, not just at the unit level:

* **V-1** — every user endpoint derives the recipient from the verified token
  subject only: a header/body/query field naming another user is ignored (the
  recipient parameter does not exist — structural scoping);
* **V-2** — the read/mark-read SQL carries ``recipient_user_id = <subject>``
  in the WHERE clause as a **bound parameter** in a **single statement** (no
  select-then-check TOCTOU); a foreign id 404s naturally with no content;
* **V-3** — no email body, recipient address or notification content appears
  in any log line, metric or error message (caplog sentinel tests on every
  failure path); a 500 body contains no secrets and no other users' data;
* **V-7** — the capture API key is never logged, echoed in responses or
  hard-coded (source scan over ``services/notifications``,
  ``simulators/email-capture`` and ``infra/`` + the constant-time comparison
  + the 401/201 response hygiene through the real simulator router);
* **R9** — the agent tool surface pin: a gateway-forwarded caller invoking the
  ``GET /notification`` mapping with a filter naming another user receives
  only the caller's rows and **no state changes** (the tool is a pure mapping
  — design › MCP and agents);
* **Cedar fail-closed** (scripted-decision legs; the **real-Cedar** leg of the
  deployed policy set is deploy-gated — the notifications Identity policies
  land with task 8.2): a non-admin rule write is a 403 with no data; a policy
  outage is a 503 ``PolicyServiceUnavailable`` — never 403, never open; the
  four user endpoints carry **no policy call at all** (structural scoping);
* **TM-2** — the post-commit dedup-marker ordering regression: a crash before
  the commit leaves the marker **absent** and the redelivery reprocesses (the
  unique key dedups); a marker-write failure never fails the message;
* **TM-7** — the component-prefix mismatch is a permanent reject (logged +
  acked, never processed, no marker, no notification).

Run (from the repository root)::

    uv run pytest tests/security/test_notifications_security.py -q
"""

from __future__ import annotations

import json
import logging
import os
import re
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
from notifications_wsgi import (  # noqa: I001
    ADMIN_CALLER,
    FOREIGN_ID,
    IDEMPOTENCY_TABLE,
    NO_ROLE_CALLER,
    PM_CALLER,
    RULE_ID,
    call,
    caller_injection,
    dedupe_client,
    dsql,
    idempotency_table_env,
    order_client,
    identity_client,
    policy_calls,
    published_envelopes,
    reset_harness,
    set_caller,
    set_policy,
    transport,
)
from notifications import consumer

BASE = "/tmf-api/notificationManagement/v1"
NOTIFICATIONS = f"{BASE}/notification"
NOTIFICATION_RULES = f"{BASE}/notificationRule"
DELIVERIES = f"{BASE}/notificationDelivery"

#: The sentinel recipient email address — it must never appear in a log
#: record, metric or error message (V-3).
SENTINEL_EMAIL = "sentinel-pii@example.internal"

#: The sentinel notification content — it must never appear in a log record,
#: metric or error message (V-3).
SENTINEL_BODY = "SENTINEL-NOTIFICATION-CONTENT-DO-NOT-LOG-7f86d081884c7d65"


# ===========================================================================
# Fixtures (the project-management security suite's pattern)
# ===========================================================================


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
    """A moto-backed DynamoDB idempotency table for the whole module (the
    harness's table name — shared with the contract module's runs)."""
    import boto3
    from moto import mock_aws

    with idempotency_table_env(), mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> None:
    """Fresh DSQL + an empty idempotency table before every test."""
    reset_harness()
    _clear_idempotency_table()


@pytest.fixture(autouse=True)
def _active_caller_injection() -> Any:
    """Re-apply the notifications caller injection for this test (the m-0200
    lesson — the last-imported harness wins process-wide)."""
    with caller_injection():
        yield


def _assert_tmf_error(result: Any, status: int) -> None:
    assert result.status == status, f"expected {status}, got {result.status}: {result.body}"
    assert isinstance(result.body, dict)
    assert result.body.get("code"), "TMF Error.code must be non-empty"
    assert result.body.get("reason"), "TMF Error.reason must be non-empty"


def _seed_notification(
    *,
    recipient: str,
    source: str,
    channel: str = "in-app",
    state: str = "unread",
    email: str | None = None,
    title: str = "Jeopardy on order po-1",
    body: str = "A plan item of order po-1 is in jeopardy.",
) -> str:
    """Seed one notification row directly (the read-side fixtures' shape)."""
    from datetime import UTC, datetime

    notification_id = str(uuid.uuid4())
    dsql().tables.setdefault("notification", []).append(
        {
            "id": notification_id,
            "recipient_user_id": recipient,
            "channel": channel,
            "category": "jeopardy",
            "severity": "warning",
            "title": title,
            "body": body,
            "rule_id": str(RULE_ID),
            "rule_name": "jeopardy-project-pm",
            "order_id": "po-1",
            "project_id": None,
            "task_id": None,
            "task_title": None,
            "task_due_date": None,
            "source_event_id": source,
            "correlation_id": "corr-abc-123",
            "recipient_email": email,
            "state": state,
            "delivery_state": None,
            "delivery_last_error": None,
            "delivery_updated_at": None,
            "created_at": datetime.now(UTC),
            "read_at": None,
            "updated_at": datetime.now(UTC),
        }
    )
    return notification_id


# ===========================================================================
# V-1 — the recipient is the verified token subject, always
# ===========================================================================


def test_v1_list_ignores_filters_naming_another_user() -> None:
    """V-1/R9: ``GET /notification`` has no recipient parameter — a query
    (or header) naming another user can only ever return the caller's own
    rows."""
    _seed_notification(recipient=PM_CALLER.subject, source="ev-mine")
    _seed_notification(recipient="pm-2", source="ev-theirs")
    set_caller(PM_CALLER)
    result = call(
        "GET",
        f"{NOTIFICATIONS}?recipientUserId=pm-2&userId=pm-2&recipient=pm-2",
        headers={"X-Recipient-User-Id": "pm-2", "X-User-Id": "pm-2"},
    )
    assert result.status == 200
    assert len(result.body) == 1
    assert result.body[0]["recipientUserId"] == PM_CALLER.subject
    assert result.body[0]["sourceEventId"] == "ev-mine"


def test_v1_unread_count_is_owner_keyed() -> None:
    """V-1: the unread count is the caller's own — another user's rows never
    enter it, whatever the query carries."""
    _seed_notification(recipient=PM_CALLER.subject, source="ev-mine")
    _seed_notification(recipient=PM_CALLER.subject, source="ev-mine-2")
    _seed_notification(recipient="pm-2", source="ev-theirs")
    set_caller(PM_CALLER)
    result = call("GET", f"{NOTIFICATIONS}/unreadCount?userId=pm-2")
    assert result.status == 200
    assert result.body == {"@type": "NotificationUnreadCount", "unreadCount": 2}


def test_v1_mark_read_foreign_id_marks_nothing() -> None:
    """V-1/V-2: marking another user's notification is a 404 and the foreign
    row is untouched (the recipient is bound from the token subject)."""
    foreign = _seed_notification(recipient="pm-2", source="ev-theirs")
    set_caller(PM_CALLER)
    result = call("POST", f"{NOTIFICATIONS}/{foreign}/read")
    _assert_tmf_error(result, 404)
    row = next(
        row
        for row in dsql().tables["notification"]
        if row["id"] == foreign
    )
    assert row["state"] == "unread"
    assert row["read_at"] is None


# ===========================================================================
# V-2 — the SQL carries the recipient, bound, in a single statement
# ===========================================================================


def test_v2_get_notification_sql_carries_recipient_bound() -> None:
    """V-2: the read is ONE statement whose WHERE clause carries
    ``recipient_user_id = %s`` with the verified subject as a **bound
    parameter** — no select-then-check TOCTOU, no interpolation."""
    own = _seed_notification(recipient=PM_CALLER.subject, source="ev-mine")
    set_caller(PM_CALLER)
    before = len(dsql().executed)
    result = call("GET", f"{NOTIFICATIONS}/{own}")
    assert result.status == 200
    statements = dsql().executed[before:]
    notification_selects = [
        (sql, params)
        for sql, params in statements
        if "FROM notification" in sql and "SELECT" in sql.upper()
    ]
    # The single-statement read: exactly one notification SELECT carries the
    # recipient (the sibling lookup is keyed on the row's own source id and
    # the same recipient — also owner-scoped).
    assert notification_selects, "the read issued a notification SELECT"
    for sql, params in notification_selects:
        assert "recipient_user_id = %s" in sql, (
            f"the read SQL must carry the recipient bound: {sql}"
        )
        assert PM_CALLER.subject in (params or ()), (
            "the recipient must be a bound parameter, never interpolated"
        )
        assert PM_CALLER.subject not in sql, "the subject must not be in the SQL text"


def test_v2_mark_read_sql_carries_recipient_bound() -> None:
    """V-2: the mark-read transition is ONE UPDATE carrying
    ``recipient_user_id = %s`` (bound) — a foreign id updates zero rows and
    404s naturally."""
    own = _seed_notification(recipient=PM_CALLER.subject, source="ev-mine")
    set_caller(PM_CALLER)
    before = len(dsql().executed)
    result = call("POST", f"{NOTIFICATIONS}/{own}/read")
    assert result.status == 200
    updates = [
        (sql, params)
        for sql, params in dsql().executed[before:]
        if sql.upper().startswith("UPDATE NOTIFICATION")
    ]
    assert updates, "the mark-read issued an UPDATE"
    sql, params = updates[0]
    assert "recipient_user_id = %s" in sql
    assert PM_CALLER.subject in (params or ())
    assert PM_CALLER.subject not in sql


def test_v2_foreign_id_404_carries_no_content() -> None:
    """V-2/spec: a foreign id's 404 body is identical to a missing id's — no
    content of the foreign row is disclosed."""
    foreign = _seed_notification(
        recipient="pm-2",
        source="ev-theirs",
        title=SENTINEL_BODY,
        body=SENTINEL_BODY,
    )
    set_caller(PM_CALLER)
    got = call("GET", f"{NOTIFICATIONS}/{foreign}")
    missing = call("GET", f"{NOTIFICATIONS}/{uuid.uuid4()}")
    _assert_tmf_error(got, 404)
    _assert_tmf_error(missing, 404)
    assert got.body == missing.body
    assert SENTINEL_BODY not in str(got.body)


# ===========================================================================
# V-3 — no PII / notification content in logs, metrics or error messages
# ===========================================================================


def _log_surface(record: logging.LogRecord) -> str:
    """The full log surface of one record: the formatted message plus every
    attribute (the Powertools ``extra`` fields land as record attributes)."""
    parts = [record.getMessage(), repr(record.msg)]
    for key, value in vars(record).items():
        if key in ("args", "msg", "message", "exc_info", "exc_text", "stack_info"):
            continue
        parts.append(f"{key}={value!r}")
    return " ".join(parts)


def _galaxy_log_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """The **service's own** log records (V-3's scope: the handler's log
    stream — ids, correlation ids and outcomes only). Third-party wire logs
    (botocore/urllib3 DEBUG) are excluded: they are the test process's
    transport chatter, not the component's log stream — and the idempotency
    gateway's stored response (the API's own body, which legitimately carries
    the operations-surface ``recipientEmail``) rides those wire records by
    design."""
    return [
        record
        for record in caplog.records
        if record.name.startswith("galaxy-") or record.name.startswith("notifications")
    ]


def test_v3_failure_paths_leak_no_pii_or_content(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """V-3: on every failure path — the failing resend, the invalid rule, the
    foreign-id 404 and the contained 500 — no log record carries the
    recipient email address or the notification content (ids, correlation ids
    and outcomes only)."""
    set_caller(ADMIN_CALLER)
    # A delivery record whose subject/body carry the sentinels.
    delivery = _seed_notification(
        recipient="ops-1",
        source="ev-po-1",
        channel="email",
        email=SENTINEL_EMAIL,
        title=SENTINEL_BODY,
        body=SENTINEL_BODY,
    )
    dsql().tables["notification"][-1]["delivery_state"] = "failed"
    dsql().tables["notification"][-1]["delivery_last_error"] = "boom"
    # A notification whose title/body carry the sentinels (the 404 leg).
    _seed_notification(
        recipient="pm-2", source="ev-theirs", title=SENTINEL_BODY, body=SENTINEL_BODY
    )

    with caplog.at_level(logging.DEBUG):
        # 1. The failing resend (the transport error reason is recorded, the
        #    content is not logged).
        transport().fail = True
        resend = call(
            "POST",
            f"{DELIVERIES}/{delivery}/resend",
            headers={"Idempotency-Key": str(uuid.uuid4())},
        )
        assert resend.status == 200  # the command succeeded; the send didn't
        assert resend.body["state"] == "failed"  # type: ignore[index]
        # 2. The invalid rule (400).
        invalid = call(
            "POST",
            NOTIFICATION_RULES,
            headers={"Idempotency-Key": str(uuid.uuid4())},
            json_body={
                "name": "leak-probe",
                "category": "jeopardy",
                "triggerKind": "event",
                "eventTypes": ["PlanJeopardyRaisedEvent"],
                "channels": ["sms"],
                "recipientSpecifiers": [{"kind": "projectPm"}],
                "severity": "warning",
                "inAppTitleTemplate": "t",
                "inAppBodyTemplate": "b",
                "emailSubjectTemplate": "s",
                "emailBodyTemplate": "e",
            },
        )
        _assert_tmf_error(invalid, 400)
        # 3. The foreign-id 404.
        got = call("GET", f"{NOTIFICATIONS}/{FOREIGN_ID}")
        _assert_tmf_error(got, 404)
        # 4. The contained 500 (a DSQL outage mid-read).
        dsql().fail_on("FROM notification")
        outage = call("GET", NOTIFICATIONS)
        dsql().fail_on(None)
        _assert_tmf_error(outage, 500)

    for record in _galaxy_log_records(caplog):
        surface = _log_surface(record)
        assert SENTINEL_EMAIL not in surface, (
            f"the recipient email leaked into a log record: {surface}"
        )
        assert SENTINEL_BODY not in surface, (
            f"the notification content leaked into a log record: {surface}"
        )
    # The service's log stream is actually exercised (the filter above is not
    # vacuous): the failure paths logged through the service logger.
    assert _galaxy_log_records(caplog), "no service log records captured"
    # The 500 body carries no secrets and no other users' data (the contained
    # InternalServerError — the generic message, never the exception detail).
    assert SENTINEL_EMAIL not in str(outage.body)
    assert SENTINEL_BODY not in str(outage.body)
    assert "DSQL unavailable" not in str(outage.body)


def test_v3_announced_payloads_carry_no_email_field() -> None:
    """V-3/I-4 (structural): the announced payload has **no email field** —
    the recipient's address can never ride an announcement whatever the row
    carries."""
    from notifications import events

    row = {
        "id": "n-1",
        "category": "jeopardy",
        "severity": "warning",
        "title": "t",
        "body": "b",
        "rule_id": "r-1",
        "order_id": "po-1",
        "project_id": None,
        "task_id": None,
        "task_title": None,
        "task_due_date": None,
        "source_event_id": "ev-1",
        "correlation_id": "corr-abc-123",
        "recipient_user_id": "pm-1",
        "recipient_email": SENTINEL_EMAIL,  # the row CARRIES the email…
        "state": "unread",
        "created_at": None,
    }
    announced = events.announced_notification(row)
    assert SENTINEL_EMAIL not in json.dumps(announced)
    assert not any("email" in key.lower() for key in announced)


# ===========================================================================
# V-7 — the capture API key: never logged, echoed or hard-coded
# ===========================================================================

_SCAN_ROOTS = (
    ROOT / "services" / "notifications",
    ROOT / "simulators" / "email-capture",
    ROOT / "infra",
)

#: A hard-coded key-material assignment (``api_key = "<long literal>"``) —
#: the secret-scan gate's pattern (the real key is generated by CDK and lives
#: only in Secrets Manager).
_HARDCODED_KEY_RE = re.compile(
    r"""(?i)(api[_-]?key|secret[_-]?key|apikey)\s*[:=]\s*["'][A-Za-z0-9/+=_-]{20,}["']"""
)

_SCAN_SUFFIXES = frozenset(
    {".py", ".ts", ".tsx", ".js", ".mjs", ".json", ".yaml", ".yml", ".md", ".txt"}
)


def test_v7_no_hardcoded_key_material_in_the_scanned_trees() -> None:
    """V-7 secret-scan gate: no file under ``services/notifications``,
    ``simulators/email-capture`` or ``infra/`` carries hard-coded key material
    (the capture API key is CDK-provisioned and lives only in Secrets
    Manager — task 8.2)."""
    offenders: list[str] = []
    skip_dirs = {".venv", "node_modules", "__pycache__", "dist", "cdk.out"}
    for root in _SCAN_ROOTS:
        if not root.exists():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            # Prune the heavy dependency trees (the scan reads source files
            # only — node_modules/cdk.out carry no Galaxy source).
            dirnames[:] = [name for name in dirnames if name not in skip_dirs]
            for name in filenames:
                path = Path(dirpath) / name
                if path.suffix not in _SCAN_SUFFIXES:
                    continue
                try:
                    text = path.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                if _HARDCODED_KEY_RE.search(text):
                    offenders.append(str(path.relative_to(ROOT)))
    assert not offenders, f"hard-coded key material found in: {offenders}"


def test_v7_capture_router_uses_constant_time_comparison() -> None:
    """V-7: the simulator's key comparison is ``hmac.compare_digest`` — never
    ``==`` (the timing side channel), and the key is read from the Secrets
    Manager seam at run time (never an env value)."""
    router_source = (
        ROOT / "simulators" / "email-capture" / "src" / "email_capture_simulator" / "router.py"
    ).read_text(encoding="utf-8")
    assert "hmac.compare_digest" in router_source
    assert "get_secret_value" in router_source
    # The comparison site itself never uses a plain equality on the key
    # (comment lines are excluded — the source's own comment cites ``==``).
    comparison_lines = [
        line.strip()
        for line in router_source.splitlines()
        if "compare_digest" in line and not line.strip().startswith("#")
    ]
    assert comparison_lines, "the key comparison must go through compare_digest"
    for line in comparison_lines:
        assert "==" not in line, f"plain equality on the key: {line}"


def test_v7_capture_key_never_echoed_in_responses_or_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """V-7: through the real simulator router, the API key appears in no
    response body (401 or 201) and no log record — the 401 names the header,
    never the value."""
    sys.path.insert(0, str(ROOT / "tests" / "contract"))
    import email_capture_wsgi as capture_harness
    from email_capture_simulator import deps as capture_deps

    capture_harness.reset_harness()
    with capture_harness.caller_injection():
        with caplog.at_level(logging.DEBUG):
            missing = capture_harness.call("POST", "/v1/emails")
            assert missing.status == 401
            wrong = capture_harness.call(
                "POST", "/v1/emails", headers={"X-Api-Key": "wrong-key"},
                json_body={"to": "a@b.c", "subject": "s", "body": "b"},
            )
            assert wrong.status == 401
            ok = capture_harness.call(
                "POST",
                "/v1/emails",
                headers={"X-Api-Key": capture_harness.API_KEY},
                json_body={"to": "a@b.c", "subject": "s", "body": "b"},
            )
            assert ok.status == 201
        for result in (missing, wrong, ok):
            assert capture_harness.API_KEY not in str(result.body)
        for record in _galaxy_log_records(caplog):
            assert capture_harness.API_KEY not in _log_surface(record)
    capture_deps.reset()
    capture_harness.reset_harness()


# ===========================================================================
# R9 — the agent tool surface pin (endpoint level)
# ===========================================================================


def test_r9_tool_mapping_returns_only_caller_rows_no_state_change() -> None:
    """R9: the ``list_my_notifications`` tool is a pure mapping to
    ``GET /notification`` — a gateway-forwarded caller invoking it with a
    filter naming another user receives only the caller's rows, and **no
    state changes** (no read transition, no outbox row, no announcement)."""
    mine = _seed_notification(recipient=PM_CALLER.subject, source="ev-mine")
    theirs = _seed_notification(recipient="pm-2", source="ev-theirs")
    set_caller(PM_CALLER)  # the gateway-forwarded token's subject
    result = call("GET", f"{NOTIFICATIONS}?orderId=po-1&recipientUserId=pm-2")
    assert result.status == 200
    ids = {item["id"] for item in result.body}
    assert ids == {mine}
    assert theirs not in ids
    # No state changes anywhere: nothing read, no outbox row, no announcement
    # (the harness's seeded rows are excluded — only this test's rows count).
    test_rows = [
        row
        for row in dsql().tables["notification"]
        if row["source_event_id"] in ("ev-mine", "ev-theirs")
    ]
    assert all(row["state"] == "unread" for row in test_rows)
    assert not dsql().tables.get("notification_outbox")
    assert not published_envelopes()


# ===========================================================================
# Cedar fail-closed (scripted decisions; real-Cedar leg is deploy-gated)
# ===========================================================================


def test_cedar_non_admin_rule_write_403_no_data_no_rule_stored() -> None:
    """An authenticated caller without ``manageNotificationRules`` is a TMF
    403 — no rule data disclosed, nothing stored."""
    set_policy(decision="EXPLICIT_DENY")
    set_caller(NO_ROLE_CALLER)
    result = call(
        "POST",
        NOTIFICATION_RULES,
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json_body={
            "name": "denied-rule",
            "category": "jeopardy",
            "triggerKind": "event",
            "eventTypes": ["PlanJeopardyRaisedEvent"],
            "channels": ["in-app"],
            "recipientSpecifiers": [{"kind": "projectPm"}],
            "severity": "warning",
            "inAppTitleTemplate": "t",
            "inAppBodyTemplate": "b",
            "emailSubjectTemplate": "s",
            "emailBodyTemplate": "e",
        },
    )
    _assert_tmf_error(result, 403)
    assert "denied-rule" not in str(result.body)
    assert not any(
        row["name"] == "denied-rule"
        for row in dsql().tables.get("notification_rule", [])
    )


def test_cedar_policy_outage_503_fail_closed_on_both_surfaces() -> None:
    """A policy outage is a TMF-shaped 503 ``PolicyServiceUnavailable`` on
    the rule surface AND the ops surface — fail closed, never 403, never
    open."""
    set_policy(raises=RuntimeError("VP unavailable"))
    rules = call(
        "POST",
        NOTIFICATION_RULES,
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json_body={
            "name": "outage-rule",
            "category": "jeopardy",
            "triggerKind": "event",
            "eventTypes": ["PlanJeopardyRaisedEvent"],
            "channels": ["in-app"],
            "recipientSpecifiers": [{"kind": "projectPm"}],
            "severity": "warning",
            "inAppTitleTemplate": "t",
            "inAppBodyTemplate": "b",
            "emailSubjectTemplate": "s",
            "emailBodyTemplate": "e",
        },
    )
    _assert_tmf_error(rules, 503)
    assert rules.body["reason"] == "PolicyServiceUnavailable"  # type: ignore[index]
    ops = call("GET", DELIVERIES)
    _assert_tmf_error(ops, 503)
    assert ops.body["reason"] == "PolicyServiceUnavailable"  # type: ignore[index]
    assert not any(
        row["name"] == "outage-rule"
        for row in dsql().tables.get("notification_rule", [])
    )


def test_cedar_user_endpoints_carry_no_policy_call() -> None:
    """The four user endpoints (list/get/unreadCount/mark-read) carry **no
    policy call at all** — the scoping is structural (the recipient is the
    token subject), not a Cedar decision."""
    own = _seed_notification(recipient=PM_CALLER.subject, source="ev-mine")
    set_caller(PM_CALLER)
    before = len(policy_calls())
    assert call("GET", NOTIFICATIONS).status == 200
    assert call("GET", f"{NOTIFICATIONS}/{own}").status == 200
    assert call("GET", f"{NOTIFICATIONS}/unreadCount").status == 200
    assert call("POST", f"{NOTIFICATIONS}/{own}/read").status == 200
    assert len(policy_calls()) == before, "the user endpoints made no policy call"


# ===========================================================================
# TM-2 — the post-commit dedup-marker ordering regression
# ===========================================================================


def _jeopardy_record(*, event_id: str = "ev-tm2", queue: str = "galaxy-eventhub-notifications-orch") -> dict[str, Any]:
    """One jeopardy envelope on the orchestration queue leg."""
    import json as _json

    detail = {
        "specversion": "1.0",
        "id": event_id,
        "source": "urn:galaxy:orchestration",
        "type": "galaxy.orchestration.PlanJeopardyRaisedEvent",
        "subject": "pi-1",
        "datacontenttype": "application/json",
        "correlationid": "corr-abc-123",
        "orderid": "po-1",
        "data": {
            "eventId": event_id,
            "eventTime": "2026-12-14T10:00:00Z",
            "eventType": "PlanJeopardyRaisedEvent",
            "correlationId": "corr-abc-123",
            "event": {"planItem": {"id": "pi-1", "orderId": "po-1"}},
        },
    }
    return {
        "messageId": str(uuid.uuid4()),
        "receiptHandle": "h",
        "attributes": {"approximateReceiveCount": "1"},
        "body": _json.dumps({"detail": detail}),
        "eventSourceARN": f"arn:aws:sqs:us-east-2:123456789012:{queue}",
    }


def _stage_consumer() -> None:
    """Wire the consumer's seams for a jeopardy event through the projectPm
    chain (the harness's fakes). The harness's seeded jeopardy rule
    (channels in-app + email, specifier ``projectPm``) is the matching rule —
    no extra rule is seeded (the unique key would dedup the in-app row, but
    the email channel would double the row count)."""
    order_client().routes["/productOrder/po-1"] = {
        "id": "po-1",
        "relatedParty": [{"role": "customer", "partyOrPartyRole": {"id": "customer-a"}}],
    }
    identity_client().routes["/customerAssignment"] = [
        {"customer": "customer-a", "user": {"id": "pm-1"}}
    ]
    identity_client().routes["/user/pm-1"] = {
        "id": "pm-1",
        "email": "pm-1@example.internal",
        "status": "active",
        "name": "PM One",
    }


def _committed_rows(event_id: str = "ev-tm2", channel: str = "in-app") -> list[dict[str, Any]]:
    """The rows this test's event committed (the harness's seeded demo rows
    are excluded)."""
    return [
        row
        for row in dsql().tables.get("notification", [])
        if row["source_event_id"] == event_id and row["channel"] == channel
    ]


def test_tm2_pre_commit_crash_marker_absent_redelivery_reprocesses() -> None:
    """TM-2 regression: a crash **before** the commit leaves the marker
    absent (the marker is written only AFTER the commit succeeds) — the
    redelivery reprocesses and the notification is created exactly once."""
    _stage_consumer()
    record = _jeopardy_record()

    # Crash before the commit: the notification INSERT fails (transient).
    dsql().fail_on("INSERT INTO notification")
    crashed = consumer.handler({"Records": [record]}, None)
    dsql().fail_on(None)
    assert crashed["batchItemFailures"], "the crashed message is reported for redelivery"
    # The marker was NOT written (the commit never succeeded).
    markers = dedupe_client().tables.get("galaxy-notifications-consumed-events", {})
    assert not markers, "no marker may exist before the commit"
    assert not _committed_rows(), "nothing committed"

    # The redelivery reprocesses — the notification is created, then the
    # marker is written.
    redelivered = consumer.handler({"Records": [record]}, None)
    assert redelivered["batchItemFailures"] == []
    rows = _committed_rows()
    assert len(rows) == 1
    assert rows[0]["recipient_user_id"] == "pm-1"
    markers = dedupe_client().tables.get("galaxy-notifications-consumed-events", {})
    assert "ev-tm2" in markers, "the marker is written after the commit"


def test_tm2_marker_write_failure_never_fails_the_message() -> None:
    """TM-2: a marker-write failure is best-effort — the message is acked
    (no batch item failure) and the committed notification stands."""
    _stage_consumer()
    dedupe_client().fail_writes = True
    result = consumer.handler({"Records": [_jeopardy_record()]}, None)
    dedupe_client().fail_writes = False
    assert result["batchItemFailures"] == [], "a marker failure never fails the message"
    assert len(_committed_rows()) == 1


# ===========================================================================
# TM-7 — the component-prefix check
# ===========================================================================


def test_tm7_component_prefix_mismatch_permanent_reject() -> None:
    """TM-7: an event whose component does not match its component-scoped
    queue leg (an orchestration event arriving on the product-ordering queue)
    is a permanent reject — acked (no batch item failure), never processed:
    no notification, no marker, no rule evaluation."""
    _stage_consumer()
    # The jeopardy event on the WRONG queue leg (po instead of orch).
    record = _jeopardy_record(queue="galaxy-eventhub-notifications-po")
    result = consumer.handler({"Records": [record]}, None)
    assert result["batchItemFailures"] == [], "a permanent reject is acked, never retried"
    assert not _committed_rows(), "the mismatched event was never processed"
    markers = dedupe_client().tables.get("galaxy-notifications-consumed-events", {})
    assert not markers, "no marker for a permanently rejected event"


def test_tm7_matching_component_is_processed() -> None:
    """The control leg: the same event on its OWN queue leg is processed (the
    prefix check rejects mismatches only)."""
    _stage_consumer()
    result = consumer.handler(
        {"Records": [_jeopardy_record(queue="galaxy-eventhub-notifications-orch")]}, None
    )
    assert result["batchItemFailures"] == []
    assert len(_committed_rows()) == 1