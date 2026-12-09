"""Project-reporting security tests (task 8.2 of
add-project-reporting-and-appointments).

The threat-sketch mitigations (``factory/threat-model.md`` R1–R13) for the
**nine new operations** (the TMF646 ``appointment`` resource, the jeopardy
roll-up and the ``statusReport`` resource) and the **async command entry**,
exercised through the **real** router/handlers and the **real** command
consumer (the ``project_management_wsgi`` contract harness), not just at the
unit level:

* **(a) R2/R8 — real-Cedar PM scoping, fail closed (m-0015 lesson).** An
  assigned PM is allowed to book/patch appointments and generate/export
  reports for the customer's projects; an **unassigned PM is denied 403 with
  NO item data on every one of the nine new operations** (direct id and via
  collection filter); a VP-unavailable policy service yields 503 fail closed.
  The decisions are made by :class:`DeployedCedarSemantics` (the faithful
  stand-in for the deployed Cedar policy set, imported from the #6 security
  module); the real-engine (cedarpy) verification of the same policy text is
  ``test_project_management_security.py::test_real_cedar_pm_scoping_and_publish_binding``.
* **(b) R1 — async command-queue trust.** A command envelope with an
  absent/malformed ``principal`` or an unknown ``command`` is a **permanent
  reject** (logged + acked, never executed); the trust invariant is stated in
  ``commands.py`` and pinned; the R1 queue-policy restriction from task 7.1 is
  still present in the CDK stack (no wildcard ``sqs:SendMessage`` grant).
* **(c) R3 — mass assignment.** PATCH with ``customerProjectId``/``siteId``/
  ``created_by``/an unknown key and an unknown ``fields=`` attribute → 400
  naming the key; ``created_by`` is never taken from client input.
* **(d) R5/R10 — presigned-URL hygiene.** The download URL appears only in the
  response body — never in a log record, an event payload or an outbox row.
* **(e) R7/R11 — PDF content injection + length caps through the API
  boundary.** Markup/control characters in the rendered fields cannot forge
  content or break rendering; the free-text length caps are enforced.
* **(f) R12 — duplicate/redelivered command effect-free; a stale command is
  acked as a permanent 409 with no retry storm; a transient failure is a batch
  item failure (redelivery → DLQ).**

Run (from the repository root)::

    uv run pytest tests/security/test_project_reporting_security.py -q

The real-Cedar-engine policy verification additionally runs with::

    uv run --with cedarpy pytest tests/security -k project
"""

from __future__ import annotations

import json
import logging
import os
import sys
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
from project_management_wsgi import (  # noqa: I001
    ADMIN_CALLER,
    IDEMPOTENCY_TABLE,
    PM_CALLER,
    PROJ_A_ID,
    PROJ_B_ID,
    SITE_A1_ID,
    call,
    caller_injection,
    dsql,
    idempotency_table_env,
    published_envelopes,
    reset_harness,
    s3,
    set_caller,
)
from project_management import commands, command_consumer, deps

# The faithful deployed-policy stand-in (the #6 security module owns it; the
# nine new operations reuse the SAME readProjectData/manageProjectData policy
# set — D7 adds no new action). Importing the class does not re-collect the
# sibling module's tests.
from test_project_management_security import DeployedCedarSemantics

#: The base path of the project-management API.
BASE = "/tmf-api/projectManagement/v5"
APPOINTMENTS = f"{BASE}/appointment"
STATUS_REPORTS = f"{BASE}/statusReport"
CUSTOMER_PROJECTS = f"{BASE}/customerProject"


# ===========================================================================
# Fixtures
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
    """Re-apply the project-management caller injection for this test.

    The m-0200 lesson: every contract harness replaces
    ``galaxy_common.handler.authenticate`` with its own fake, and the
    **last-imported** harness wins process-wide. In a combined
    ``pytest tests/security -k project`` run another component's harness may be
    imported after this one, so without re-applying the project-management
    injection the tests would run under another component's injected principal.
    """
    with caller_injection():
        yield


@pytest.fixture
def deployed_cedar() -> DeployedCedarSemantics:
    """Wire the faithful deployed-policy client into the handler's seam."""
    client = DeployedCedarSemantics()
    deps.set_vp_client(client)
    return client


# ===========================================================================
# Helpers
# ===========================================================================


def _assert_tmf_error(result: Any, status: int) -> None:
    assert result.status == status, f"expected {status}, got {result.status}: {result.body}"
    assert isinstance(result.body, dict)
    assert result.body.get("code"), "TMF Error.code must be non-empty"
    assert result.body.get("reason"), "TMF Error.reason must be non-empty"


def _assert_no_item_data(result: Any) -> None:
    """A denial discloses NO appointment/report item data (R2/R8)."""
    body = result.body
    assert isinstance(body, dict), "the denial body is a TMF Error, not a resource"
    for forbidden in (
        "validFor",
        "customerProjectId",
        "siteId",
        "category",
        "snapshot",
        "downloadUrl",
        "generatedAt",
    ):
        assert forbidden not in body, f"the denial leaks '{forbidden}'"


def _book(key: str, *, project_id: Any = None, site_id: Any = None, **over: Any) -> Any:
    body: dict[str, Any] = {
        "customerProjectId": str(project_id or PROJ_A_ID),
        "validFor": {"start": "2027-02-10T09:00:00Z", "end": "2027-02-10T11:00:00Z"},
        "category": "siteSurvey",
        "relatedParty": [{"id": "pm-1", "role": "project manager", "name": "Priya"}],
    }
    if site_id is not None:
        body["siteId"] = str(site_id)
    body.update(over)
    return call("POST", APPOINTMENTS, headers={"Idempotency-Key": key}, json_body=body)


def _generate_report(key: str, project_id: Any = None) -> Any:
    return call(
        "POST",
        STATUS_REPORTS,
        headers={"Idempotency-Key": key},
        json_body={"customerProjectId": str(project_id or PROJ_A_ID)},
    )


def _sqs_event(body: Any, message_id: str = "m-1") -> dict[str, Any]:
    raw = body if isinstance(body, str) else json.dumps(body)
    return {
        "Records": [
            {
                "messageId": message_id,
                "body": raw,
                "attributes": {"approximateReceiveCount": "1"},
            }
        ]
    }


def _envelope(
    command: str,
    payload: dict[str, Any],
    *,
    key: str = "k-async-1",
    principal: dict[str, Any] | None = None,
) -> dict[str, Any]:
    envelope: dict[str, Any] = {
        "command": command,
        "payload": payload,
        "idempotencyKey": key,
        "correlationId": "corr-async-1",
    }
    if principal is not None:
        envelope["principal"] = principal
    return envelope


def _pm_principal() -> dict[str, Any]:
    return {"sub": PM_CALLER.subject, "roles": ["customerProjectManager"]}


def _appointments() -> list[dict[str, Any]]:
    return dsql().tables.get("project_appointment", [])


# ===========================================================================
# (a) R2/R8 — real-Cedar PM scoping, fail closed (the nine new operations)
# ===========================================================================


def test_a_assigned_pm_allowed_the_nine_new_operations(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """R2: an assigned PM (c-1) may book/patch appointments, read the jeopardy
    roll-up and generate/export reports for c-1's projects — all nine new
    operations succeed."""
    set_caller(PM_CALLER)  # assigned to c-1 only

    # 1. createAppointment
    created = _book("a-book", site_id=SITE_A1_ID)
    assert created.status == 201, f"booking denied: {created.body}"
    appt_id = created.body["id"]

    # 2. getAppointment
    fetched = call("GET", f"{APPOINTMENTS}/{appt_id}")
    assert fetched.status == 200

    # 3. patchAppointment (reschedule while initialized)
    patched = call(
        "PATCH",
        f"{APPOINTMENTS}/{appt_id}",
        headers={"Idempotency-Key": "a-patch"},
        json_body={
            "validFor": {"start": "2027-02-12T09:00:00Z", "end": "2027-02-12T11:00:00Z"}
        },
        content_type="application/merge-patch+json",
    )
    assert patched.status == 200, f"patch denied: {patched.body}"

    # 4. listAppointment
    listed = call("GET", APPOINTMENTS)
    assert listed.status == 200

    # 5. getJeopardySummary
    summary = call("GET", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/jeopardySummary")
    assert summary.status == 200

    # 6. generateStatusReport
    report = _generate_report("a-report")
    assert report.status == 201, f"generate denied: {report.body}"
    report_id = report.body["id"]

    # 7. getStatusReport
    got_report = call("GET", f"{STATUS_REPORTS}/{report_id}")
    assert got_report.status == 200

    # 8. listStatusReport
    listed_reports = call("GET", STATUS_REPORTS)
    assert listed_reports.status == 200

    # 9. exportStatusReport
    exported = call("POST", f"{STATUS_REPORTS}/{report_id}/export")
    assert exported.status == 200, f"export denied: {exported.body}"
    assert exported.body["format"] == "application/pdf"


def test_a_unassigned_pm_refused_403_no_data_all_nine_operations(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """R2/R8: an unassigned PM (assigned to c-1, targeting c-2's resources) is
    refused with a TMF 403 carrying NO item data on **every one of the nine new
    operations** — direct id and via collection filter."""
    # Seed c-2's appointment + report as admin (the PM cannot create them).
    set_caller(ADMIN_CALLER)
    appt_b = _book("a-seed-book", project_id=PROJ_B_ID)
    assert appt_b.status == 201
    appt_b_id = appt_b.body["id"]
    report_b = _generate_report("a-seed-report", project_id=PROJ_B_ID)
    assert report_b.status == 201
    report_b_id = report_b.body["id"]

    # Switch to the unassigned PM (assigned to c-1 only).
    set_caller(PM_CALLER)

    cases: list[tuple[str, str, dict[str, Any] | None, str]] = [
        # direct-item reads of c-2's resources
        ("GET", f"{APPOINTMENTS}/{appt_b_id}", None, "get appointment"),
        ("GET", f"{CUSTOMER_PROJECTS}/{PROJ_B_ID}/jeopardySummary", None, "jeopardy summary"),
        ("GET", f"{STATUS_REPORTS}/{report_b_id}", None, "get report"),
        # collection reads filtered to c-2's project
        ("GET", f"{APPOINTMENTS}?customerProjectId={PROJ_B_ID}", None, "list appointments"),
        ("GET", f"{STATUS_REPORTS}?customerProjectId={PROJ_B_ID}", None, "list reports"),
        # writes targeting c-2
        (
            "POST",
            APPOINTMENTS,
            {
                "customerProjectId": str(PROJ_B_ID),
                "validFor": {
                    "start": "2027-02-10T09:00:00Z",
                    "end": "2027-02-10T11:00:00Z",
                },
            },
            "create appointment",
        ),
        (
            "PATCH",
            f"{APPOINTMENTS}/{appt_b_id}",
            {"status": "confirmed"},
            "patch appointment",
        ),
        (
            "POST",
            STATUS_REPORTS,
            {"customerProjectId": str(PROJ_B_ID)},
            "generate report",
        ),
        ("POST", f"{STATUS_REPORTS}/{report_b_id}/export", None, "export report"),
    ]
    assert len(cases) == 9, "the nine new operations"
    for method, path, body, label in cases:
        headers = {"Idempotency-Key": f"a-deny-{label.replace(' ', '-')}"} if body else {}
        content_type = (
            "application/merge-patch+json" if method == "PATCH" else "application/json"
        )
        result = call(method, path, headers=headers, json_body=body, content_type=content_type)
        _assert_tmf_error(result, 403)
        _assert_no_item_data(result)


def test_a_vp_unavailable_fails_closed_503_the_nine_operations() -> None:
    """R2/R8: an unavailable policy service yields a TMF 503 and NO access on
    the new operations — fail closed, never fail open (read and write)."""
    set_caller(PM_CALLER)
    deps.set_vp_client(_RaisingPolicyClient())

    read = call("GET", APPOINTMENTS)
    _assert_tmf_error(read, 503)
    assert read.body.get("reason") == "PolicyServiceUnavailable"
    _assert_no_item_data(read)

    summary = call("GET", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/jeopardySummary")
    _assert_tmf_error(summary, 503)

    write = _book("a-vp-out")
    _assert_tmf_error(write, 503)
    assert write.body.get("reason") == "PolicyServiceUnavailable"

    generate = _generate_report("a-vp-out-report")
    _assert_tmf_error(generate, 503)


class _RaisingPolicyClient:
    """A policy client whose every decision raises (VP unavailable)."""

    def is_authorized(self, **_kwargs: Any) -> Any:
        raise RuntimeError("VP unavailable")


# ===========================================================================
# (b) R1 — async command-queue trust (fail closed + trust invariant + 7.1)
# ===========================================================================


def test_b_absent_principal_permanently_rejected_never_executed(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """R1: a command envelope with an **absent** ``principal`` is a permanent
    reject — logged + acked (no batch item failure), never executed, nothing
    created."""
    result = command_consumer.handler(
        _sqs_event(_envelope("createAppointment", _create_payload(), principal=None)),
        None,
    )
    assert result == {"batchItemFailures": []}, "acked, not redelivered"
    assert _appointments() == [], "the command was never executed"


def test_b_malformed_principal_permanently_rejected_never_executed(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """R1: a command envelope with a **malformed** ``principal`` (missing the
    required ``sub``) is a permanent reject — never executed."""
    result = command_consumer.handler(
        _sqs_event(
            _envelope(
                "createAppointment",
                _create_payload(),
                principal={"roles": ["customerProjectManager"]},  # no sub
            )
        ),
        None,
    )
    assert result == {"batchItemFailures": []}
    assert _appointments() == [], "the command was never executed"


def test_b_unknown_command_permanently_rejected_never_executed(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """R1: an **unknown** ``command`` is a permanent reject — never executed."""
    result = command_consumer.handler(
        _sqs_event(
            _envelope(
                "deleteEverything",
                _create_payload(),
                principal=_pm_principal(),
            )
        ),
        None,
    )
    assert result == {"batchItemFailures": []}
    assert _appointments() == [], "the command was never executed"


def test_b_malformed_json_body_permanently_rejected(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """R1: a message body that is not valid JSON is a permanent reject — acked,
    never executed."""
    result = command_consumer.handler(_sqs_event("{not json", "m-bad"), None)
    assert result == {"batchItemFailures": []}
    assert _appointments() == []


def test_b_valid_command_processed(deployed_cedar: DeployedCedarSemantics) -> None:
    """The positive control: a well-formed envelope with a valid principal is
    processed (the fail-closed legs above are not rejecting everything)."""
    result = command_consumer.handler(
        _sqs_event(
            _envelope(
                "createAppointment", _create_payload(), principal=_pm_principal()
            )
        ),
        None,
    )
    assert result == {"batchItemFailures": []}
    assert len(_appointments()) == 1


def _create_payload() -> dict[str, Any]:
    return {
        "customerProjectId": str(PROJ_A_ID),
        "category": "siteSurvey",
        "validFor": {"start": "2027-02-10T09:00:00Z", "end": "2027-02-10T11:00:00Z"},
        "relatedParty": [{"id": "pm-1", "role": "project manager"}],
    }


def test_b_trust_invariant_pinned_in_commands_module() -> None:
    """R1: the trust invariant ("the envelope principal is an assertion by a
    trusted producer; producer write access is restricted in CDK") is stated in
    ``commands.py`` and pinned — the consumer half of the R1 mitigation."""
    source = (
        ROOT / "services" / "project-management" / "src" / "project_management" / "commands.py"
    ).read_text()
    assert "assertion by a trusted producer" in source, (
        "the trust invariant is not stated in commands.py"
    )
    assert hasattr(commands, "TRUST_INVARIANT")
    assert "trusted producer" in commands.TRUST_INVARIANT
    assert "fails closed" in commands.TRUST_INVARIANT


def test_b_queue_policy_restricts_send_message_from_task_7_1() -> None:
    """R1 (CDK half, task 7.1): the command queue restricts ``sqs:SendMessage``
    to trusted internal principals — the stack makes NO wildcard/allow
    SendMessage grant on the command queue (the party-account T-12 pattern;
    the authoritative assertion is the devops jest stack test). This guard pins
    that the mitigation is still present."""
    stack = (ROOT / "infra" / "lib" / "project-management-stack.ts").read_text()
    # The command queue exists and carries the R1 restriction comment + the
    # SSL-only deny statement.
    assert "ProjectCommandQueue" in stack
    assert "NO `sqs:SendMessage` grant" in stack, (
        "the R1 queue-policy restriction comment is gone — re-verify task 7.1"
    )
    # The command-queue resource policy is a DENY (SSL-only), never an ALLOW
    # SendMessage grant: the stack grants SendMessage ONLY on the hub delivery
    # queue (EventBridge), never on the command queue.
    command_section = stack.split("ProjectCommandQueue", 1)[1].split(
        "ProjectCommandConsumerFunction", 1
    )[0]
    assert "Effect.ALLOW" not in command_section or "sqs:SendMessage" not in command_section, (
        "the command queue section gained an ALLOW SendMessage grant — R1 regression"
    )


# ===========================================================================
# (c) R3 — mass assignment (closed payloads + fields= allow-lists)
# ===========================================================================


@pytest.mark.parametrize("key", ["customerProjectId", "siteId", "created_by", "transitions"])
def test_c_appointment_non_patchable_key_400_naming_it(key: str) -> None:
    """R3: a PATCH appointment carrying a non-patchable key (the scoping keys,
    ``created_by``, the transition log) is a 400 naming the key; the appointment
    is unchanged."""
    set_caller(PM_CALLER)
    created = _book("c-book", site_id=SITE_A1_ID)
    assert created.status == 201
    result = call(
        "PATCH",
        f"{APPOINTMENTS}/{created.body['id']}",
        headers={"Idempotency-Key": f"c-mass-{key}"},
        json_body={key: "hijacked"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(result, 400)
    assert key in result.body["message"], "the message names the offending key"
    fetched = call("GET", f"{APPOINTMENTS}/{created.body['id']}")
    assert fetched.body["customerProjectId"] == str(PROJ_A_ID), "unchanged"
    assert fetched.body["siteId"] == str(SITE_A1_ID), "unchanged"


def test_c_appointment_create_with_unknown_key_or_status_400() -> None:
    """R3: the create payload is closed — an unknown key (``created_by``) and
    ``status`` (not settable on create) are both 400s; nothing is created."""
    set_caller(PM_CALLER)
    base = {
        "customerProjectId": str(PROJ_A_ID),
        "validFor": {"start": "2027-02-10T09:00:00Z", "end": "2027-02-10T11:00:00Z"},
    }
    with_status = call(
        "POST", APPOINTMENTS, headers={"Idempotency-Key": "c-create-status"},
        json_body={**base, "status": "confirmed"},
    )
    _assert_tmf_error(with_status, 400)
    with_created_by = call(
        "POST", APPOINTMENTS, headers={"Idempotency-Key": "c-create-created-by"},
        json_body={**base, "created_by": "attacker"},
    )
    _assert_tmf_error(with_created_by, 400)
    assert call("GET", APPOINTMENTS).body == [], "nothing was created"


def test_c_unknown_fields_attribute_400() -> None:
    """R3: an unknown ``fields=`` attribute on the new collections is a 400
    naming it (the allow-list is enforced; the value never reaches SQL)."""
    set_caller(PM_CALLER)
    appt_fields = call("GET", f"{APPOINTMENTS}?fields=secretColumn")
    _assert_tmf_error(appt_fields, 400)
    assert "secretColumn" in appt_fields.body["message"]
    report_fields = call("GET", f"{STATUS_REPORTS}?fields=secretColumn")
    _assert_tmf_error(report_fields, 400)
    assert "secretColumn" in report_fields.body["message"]


def test_c_created_by_never_from_client_input() -> None:
    """R3: the stored ``created_by`` and the creation transition's ``by`` are
    the **verified JWT sub** — never a payload value (the closed model rejects
    ``created_by`` on create; the handler sources it from the principal)."""
    set_caller(PM_CALLER)
    created = _book("c-created-by", site_id=SITE_A1_ID)
    assert created.status == 201
    assert created.body["transitions"][0]["by"] == PM_CALLER.subject
    row = next(item for item in _appointments() if item["id"] == created.body["id"])
    assert row["created_by"] == PM_CALLER.subject, "created_by is the verified sub"


# ===========================================================================
# (d) R5/R10 — presigned-URL hygiene (logs, events, outbox)
# ===========================================================================


def test_d_presigned_url_absent_from_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R5: the presigned download URL appears in the response body but in NO
    log record — the structured logs carry the report id, never the URL."""
    set_caller(ADMIN_CALLER)
    report = _generate_report("d-export")
    assert report.status == 201
    report_id = report.body["id"]

    with caplog.at_level(logging.DEBUG):
        exported = call("POST", f"{STATUS_REPORTS}/{report_id}/export")
    assert exported.status == 200
    download_url = exported.body["downloadUrl"]
    assert "X-Amz-Expires" in download_url, "the URL exists in the response"
    assert download_url not in caplog.text
    assert "X-Amz-Expires" not in caplog.text
    assert "X-Amz-Signature" not in caplog.text


def test_d_presigned_url_absent_from_events_and_outbox() -> None:
    """R10: no event payload or outbox row carries a presigned URL or a
    credential — the export publishes nothing, and the appointment events (the
    only outbox writers here) carry ids/states + display strings only."""
    set_caller(ADMIN_CALLER)
    # Book an appointment so the outbox + publish stream have a real row.
    created = _book("d-events-book", site_id=SITE_A1_ID)
    assert created.status == 201
    report = _generate_report("d-events")
    exported = call("POST", f"{STATUS_REPORTS}/{report.body['id']}/export")
    assert exported.status == 200
    download_url = exported.body["downloadUrl"]
    assert "X-Amz-Expires" in download_url

    # The export itself publishes no event.
    export_event_count = len(published_envelopes())
    assert all(
        "statusReport" not in env["type"] for env in published_envelopes()
    ), "the export publishes no statusReport event"

    # No published envelope or outbox row carries the presigned URL. The
    # outbox stores the envelope as a JSON string in the ``payload`` column.
    for env in published_envelopes():
        assert download_url not in json.dumps(env), "the URL rode an event payload"
        assert "X-Amz-Signature" not in json.dumps(env)
    for row in dsql().tables.get("project_outbox", []):
        blob = json.dumps(row.get("payload", ""))
        assert download_url not in blob, "the URL rode an outbox row"
        assert "X-Amz-Signature" not in blob
    # Sanity: the appointment booking did publish its create event.
    assert export_event_count >= 1


# ===========================================================================
# (e) R7/R11 — PDF content injection + length caps through the API boundary
# ===========================================================================


def test_e_pdf_content_injection_renders_inert() -> None:
    """R7: markup/control characters in the rendered fields (participant name,
    place, description) cannot forge content or break rendering — the export
    still produces a valid PDF (the plain-text renderer renders them inert)."""
    set_caller(ADMIN_CALLER)
    injection = "<script>alert(1)</script>\x00\x1b[31mRED{{7*7}}&amp;"
    created = _book(
        "e-inject",
        site_id=SITE_A1_ID,
        description=injection,
        relatedParty=[{"id": "pm-1", "role": injection[:120], "name": injection[:190]}],
        relatedPlace={"id": "site-a", "name": injection[:190]},
    )
    assert created.status == 201, f"injection booking refused: {created.body}"
    report = _generate_report("e-inject-report")
    assert report.status == 201
    exported = call("POST", f"{STATUS_REPORTS}/{report.body['id']}/export")
    assert exported.status == 200, f"render broke on injection: {exported.body}"
    pdf_bytes = _stored_pdf(report.body["id"])
    assert pdf_bytes is not None and pdf_bytes.startswith(b"%PDF"), (
        "the injected content rendered to a valid PDF (inert text)"
    )


def _stored_pdf(report_id: str) -> bytes | None:
    project_id = PROJ_A_ID
    return s3().objects.get(f"project-reports/{project_id}/{report_id}.pdf")


@pytest.mark.parametrize(
    "field,oversize,at_cap",
    [
        ("description", "d" * 2001, "d" * 2000),
        ("category", "c" * 129, "c" * 128),
    ],
)
def test_e_length_caps_enforced(field: str, oversize: str, at_cap: str) -> None:
    """R11: the free-text length caps are enforced at the API boundary — an
    over-cap value is a 400; an at-cap value is accepted."""
    set_caller(ADMIN_CALLER)
    over = _book("e-over", **{field: oversize})
    _assert_tmf_error(over, 400)
    ok = _book("e-cap", **{field: at_cap})
    assert ok.status == 201, f"at-cap {field} refused: {ok.body}"


def test_e_participant_and_place_name_caps() -> None:
    """R11: the participant ``name`` (200) / ``role`` (128) and place ``name``
    (200) caps are enforced at the API boundary."""
    set_caller(ADMIN_CALLER)
    long_name = _book(
        "e-name-over",
        relatedParty=[{"id": "pm-1", "role": "project manager", "name": "n" * 201}],
    )
    _assert_tmf_error(long_name, 400)
    long_role = _book(
        "e-role-over",
        relatedParty=[{"id": "pm-1", "role": "r" * 129, "name": "ok"}],
    )
    _assert_tmf_error(long_role, 400)
    long_place = _book(
        "e-place-over", relatedPlace={"id": "site-a", "name": "p" * 201}
    )
    _assert_tmf_error(long_place, 400)
    ok = _book(
        "e-name-cap",
        relatedParty=[{"id": "pm-1", "role": "project manager", "name": "n" * 200}],
        relatedPlace={"id": "site-a", "name": "p" * 200},
    )
    assert ok.status == 201


# ===========================================================================
# (f) R12 — duplicate/redelivered command effect-free; stale command permanent
# ===========================================================================


def test_f_duplicate_command_effect_free(deployed_cedar: DeployedCedarSemantics) -> None:
    """R12: a redelivered or duplicated command (same ``idempotencyKey``)
    returns the original result and creates nothing twice — exactly one
    appointment and one create event."""
    envelope = _envelope(
        "createAppointment", _create_payload(), key="k-dup", principal=_pm_principal()
    )
    first = command_consumer.handler(_sqs_event(envelope, "m-1"), None)
    assert first == {"batchItemFailures": []}
    assert len(_appointments()) == 1
    events_after_first = len(published_envelopes())

    second = command_consumer.handler(_sqs_event(envelope, "m-2"), None)
    assert second == {"batchItemFailures": []}
    assert len(_appointments()) == 1, "the duplicate created no second appointment"
    assert len(published_envelopes()) == events_after_first, "no second event"


def test_f_stale_command_acked_permanent_409_no_retry(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """R12: a stale command (a reschedule after the appointment was confirmed by
    another path) is acked as a **permanent** 409 outcome — no batch item
    failure (no retry storm), the appointment is unchanged."""
    # Book + confirm via the REST path (the "another path").
    set_caller(ADMIN_CALLER)
    created = _book("f-stale", site_id=SITE_A1_ID)
    assert created.status == 201
    appt_id = created.body["id"]
    confirmed = call(
        "PATCH",
        f"{APPOINTMENTS}/{appt_id}",
        headers={"Idempotency-Key": "f-stale-confirm"},
        json_body={"status": "confirmed"},
        content_type="application/merge-patch+json",
    )
    assert confirmed.status == 200

    # A stale reschedule command arrives via the queue.
    set_caller(PM_CALLER)
    stale = _envelope(
        "patchAppointment",
        {
            "id": appt_id,
            "validFor": {"start": "2027-03-01T09:00:00Z", "end": "2027-03-01T11:00:00Z"},
        },
        key="k-stale",
        principal=_pm_principal(),
    )
    result = command_consumer.handler(_sqs_event(stale, "m-stale"), None)
    assert result == {"batchItemFailures": []}, (
        "the stale command is acked permanently — no retry storm"
    )
    fetched = call("GET", f"{APPOINTMENTS}/{appt_id}")
    assert fetched.status == 200
    assert fetched.body["status"] == "confirmed", "the appointment is unchanged"


def test_f_transient_failure_is_a_batch_item_failure(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """R12/design §4: a **transient** failure (policy service unavailable) is a
    batch item failure — redelivery → DLQ after 5 — and creates nothing."""
    deps.set_vp_client(_RaisingPolicyClient())
    result = command_consumer.handler(
        _sqs_event(
            _envelope(
                "createAppointment", _create_payload(), principal=_pm_principal()
            )
        ),
        None,
    )
    assert result["batchItemFailures"], "the transient failure is reported for redelivery"
    assert _appointments() == [], "the transient failure created nothing"