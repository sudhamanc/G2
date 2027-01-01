"""Unit tests for the event publication (task 5.1): the envelope per event
type, the same-transaction outbox write, the publish-failure absorption, no
event on a rejected change, and the sentinel-secret log hygiene (T7)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

import pytest
import yaml
from galaxy_common import db
from galaxy_common.events import HubPublishError, build_envelope
from galaxy_common.observability import use_correlation

from project_management import deps, events, repository
from project_management.config import BASE_PATH

ROOT = Path(__file__).resolve().parents[3]
ASYNCAPI_DIR = ROOT / "contracts" / "asyncapi"
PROJECT_MANAGEMENT_ASYNCAPI = ASYNCAPI_DIR / "project-management.yaml"


def _project_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "customer_external_id": "c-1",
        "name": "Acme",
        "description": None,
        "state": "active",
        "source": "orderFeed",
        "created_at": None,
        "updated_at": None,
    }
    row.update(overrides)
    return row


# --------------------------------------------------------------------------
# Envelope per event type (type / subject / extensions)
# --------------------------------------------------------------------------


def test_customer_project_create_envelope() -> None:
    row = _project_row()
    with use_correlation("corr-1"):
        spec = events.project_create_spec(row=row, base_path=BASE_PATH, order_id="po-1")
    from galaxy_common.events import build_envelope

    envelope = build_envelope(spec, correlation_id="corr-1")
    assert envelope["type"] == "galaxy.project-management.CustomerProjectCreateEvent"
    assert envelope["source"] == "urn:galaxy:project-management"
    assert envelope["subject"] == row["id"]
    assert envelope["correlationid"] == "corr-1"
    assert envelope["orderid"] == "po-1"  # the order tie (D10)
    assert envelope["id"] == envelope["data"]["eventId"]
    assert envelope["data"]["event"]["customerProject"]["id"] == row["id"]


def test_project_state_change_envelope_has_no_orderid() -> None:
    row = _project_row(state="closed")
    spec = events.project_state_change_spec(row=row)
    from galaxy_common.events import build_envelope

    envelope = build_envelope(spec, correlation_id="corr-2")
    assert (
        envelope["type"] == "galaxy.project-management.CustomerProjectStateChangeEvent"
    )
    assert envelope["subject"] == row["id"]
    assert "orderid" not in envelope  # no order tie
    assert envelope["data"]["event"]["customerProject"] == {
        "id": row["id"],
        "state": "closed",
    }


def test_milestone_state_change_envelope_carries_orderid() -> None:
    row = {
        "id": str(uuid.uuid4()),
        "customer_project_id": str(uuid.uuid4()),
        "order_project_id": str(uuid.uuid4()),
        "name": "Order completion",
        "due_date": None,
        "state": "pending",
        "jeopardy": True,
        "jeopardy_reason": "order item oi-9 in jeopardy",
        "achieved_at": None,
        "created_at": None,
        "updated_at": None,
    }
    spec = events.milestone_state_change_spec(row=row, order_id="po-1")
    from galaxy_common.events import build_envelope

    envelope = build_envelope(spec, correlation_id="corr-3")
    assert envelope["type"] == "galaxy.project-management.MilestoneStateChangeEvent"
    assert envelope["subject"] == row["id"]
    assert envelope["orderid"] == "po-1"
    body = envelope["data"]["event"]["milestone"]
    assert body["id"] == row["id"]
    assert body["state"] == "pending"
    assert body["jeopardy"] is True
    assert body["jeopardyReason"] == "order item oi-9 in jeopardy"


def test_ra_item_and_task_state_change_envelopes() -> None:
    ra_row = {"id": str(uuid.uuid4()), "status": "closed"}
    task_row = {"id": str(uuid.uuid4()), "status": "completed"}
    from galaxy_common.events import build_envelope

    ra_envelope = build_envelope(
        events.ra_item_state_change_spec(row=ra_row), correlation_id="corr-4"
    )
    assert ra_envelope["type"] == "galaxy.project-management.RaItemStateChangeEvent"
    assert ra_envelope["subject"] == ra_row["id"]
    assert ra_envelope["data"]["event"]["raItem"] == {
        "id": ra_row["id"],
        "status": "closed",
    }

    task_envelope = build_envelope(
        events.project_task_state_change_spec(row=task_row), correlation_id="corr-5"
    )
    assert (
        task_envelope["type"] == "galaxy.project-management.ProjectTaskStateChangeEvent"
    )
    assert task_envelope["data"]["event"]["projectTask"] == {
        "id": task_row["id"],
        "status": "completed",
    }


# --------------------------------------------------------------------------
# Same-transaction outbox write (D10)
# --------------------------------------------------------------------------


def test_outbox_row_is_written_in_the_callers_transaction(dsql: Any) -> None:
    """The event row commits atomically with the change — and rolls back with
    it when the transaction aborts."""
    row = _project_row()

    def work(conn: Any) -> None:
        repository.insert_manual_project(
            conn,
            project_id=str(row["id"]),
            customer_external_id="c-1",
            name="Acme",
            description=None,
        )
        events.write_project_create_event(
            conn, row=row, base_path=BASE_PATH, order_id="po-1"
        )

    with use_correlation("corr-6"):
        db.transaction(work, provider=deps.get_provider())
    assert len(dsql.tables["project_outbox"]) == 1
    outbox_row = dsql.tables["project_outbox"][0]
    assert outbox_row["event_type"] == "CustomerProjectCreateEvent"
    assert outbox_row["aggregate_id"] == row["id"]
    assert outbox_row.get("published_at") is None

    # An aborted transaction leaves no outbox row (a rejected change
    # publishes nothing — the row rolls back with the change).
    def failing_work(conn: Any) -> None:
        events.write_project_create_event(
            conn, row=row, base_path=BASE_PATH, order_id="po-1"
        )
        raise RuntimeError("abort")

    with use_correlation("corr-7"), pytest.raises(RuntimeError):
        db.transaction(failing_work, provider=deps.get_provider())
    assert len(dsql.tables["project_outbox"]) == 1  # unchanged


def test_outbox_payload_carries_ids_and_states_only(dsql: Any) -> None:
    """T7: the payload carries ids + states — never secrets, never RAID/task
    content in full."""
    ra_row = {
        "id": str(uuid.uuid4()),
        "customer_project_id": str(uuid.uuid4()),
        "site_id": None,
        "ra_type": "risk",
        "title": "Sensitive risk title",
        "description": "sensitive description",
        "owner": "pm-1",
        "status": "closed",
        "due_date": None,
        "transitions": [],
        "created_by": "pm-1",
        "created_at": None,
        "updated_at": None,
    }
    with use_correlation("corr-8"):
        events.write_ra_item_state_change_event(dsql, row=ra_row)
    # The fake parses jsonb on write (as the real connector does), so the
    # stored payload is already the envelope object.
    payload = dsql.tables["project_outbox"][0]["payload"]
    event_body = payload["data"]["event"]["raItem"]
    assert event_body == {"id": ra_row["id"], "status": "closed"}
    assert "Sensitive risk title" not in json.dumps(payload)
    assert "sensitive description" not in json.dumps(payload)


# --------------------------------------------------------------------------
# Post-commit publish ordering (failure absorbed — the sweeper recovers)
# --------------------------------------------------------------------------


def test_publish_failure_is_absorbed(dsql: Any, publisher: Any) -> None:
    """A hub publish failure never raises (the change already committed; the
    sweeper recovers the row)."""
    publisher.raises = HubPublishError(500, "hub down")
    row = _project_row()
    with use_correlation("corr-9"):
        outbox = events.write_project_create_event(
            dsql, row=row, base_path=BASE_PATH, order_id="po-1"
        )
    # publish_rows absorbs the failure (no raise).
    events.publish_rows([outbox], provider=deps.get_provider())
    # The row stays unpublished (the sweeper will recover it).
    assert dsql.tables["project_outbox"][0].get("published_at") is None


def test_successful_publish_marks_the_row(dsql: Any, publisher: Any) -> None:
    row = _project_row()
    with use_correlation("corr-10"):
        outbox = events.write_project_create_event(
            dsql, row=row, base_path=BASE_PATH, order_id="po-1"
        )
    events.publish_rows([outbox], provider=deps.get_provider())
    assert len(publisher.published) == 1
    assert dsql.tables["project_outbox"][0].get("published_at") is not None


# --------------------------------------------------------------------------
# T7: sentinel-secret log hygiene (the M2M secret/token never reach logs)
# --------------------------------------------------------------------------


def test_m2m_secret_and_token_never_appear_in_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The sentinel secret and the exchanged token appear in NO log record."""
    from project_management import m2m

    sentinel_secret = "SENTINEL-CLIENT-SECRET-abc123"
    sentinel_token = "SENTINEL-ACCESS-TOKEN-xyz789"

    class FakeSecrets:
        def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
            assert SecretId == m2m.M2M_SECRET_NAME
            return {"SecretString": sentinel_secret}

    class FakeResponse:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload

        def read(self) -> bytes:
            return self._payload

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            pass

    captured_requests: list[Any] = []

    def fake_urlopen(request: Any, timeout: float = 10) -> FakeResponse:
        captured_requests.append(request)
        return FakeResponse(json.dumps({"access_token": sentinel_token}).encode())

    monkeypatch.setenv("GALAXY_M2M_CLIENT_ID", "client-pm-m2m")
    monkeypatch.setenv("GALAXY_AUTH_TOKEN_ENDPOINT", "https://token.example.com/token")
    monkeypatch.setattr(m2m.urllib.request, "urlopen", fake_urlopen)
    deps.set_secrets(FakeSecrets())
    m2m.reset_token_cache()

    import logging

    with caplog.at_level(logging.DEBUG):
        token = m2m.m2m_token_provider()()
    assert token == sentinel_token

    # The secret travels only in the request body (never in logs, never in
    # the returned token).
    body = captured_requests[0].data.decode()
    assert sentinel_secret in body  # the request carries it (by design)

    log_text = caplog.text
    assert sentinel_secret not in log_text
    assert sentinel_token not in log_text

    # The token is cached (a second call does not re-read the secret).
    with caplog.at_level(logging.DEBUG):
        again = m2m.m2m_token_provider()()
    assert again == sentinel_token
    assert len(captured_requests) == 1
    assert sentinel_secret not in caplog.text


def _appointment_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "customer_project_id": str(uuid.uuid4()),
        "site_id": str(uuid.uuid4()),
        "category": "siteSurvey",
        "description": "Pre-installation site survey.",
        "status": "initialized",
        "valid_for_start": "2027-02-10T09:00:00+00:00",
        "valid_for_end": "2027-02-10T11:00:00+00:00",
        "related_party": [{"id": "pm-1", "role": "project manager", "name": "Priya"}],
        "related_place": {"id": "site-a", "name": "Site A"},
        "related_entity": [],
        "transitions": [],
        "confirmed_at": None,
        "completed_at": None,
        "failed_at": None,
        "cancelled_at": None,
        "created_by": "user-pm",
        "created_at": None,
        "updated_at": None,
    }
    row.update(overrides)
    return row


def test_appointment_create_envelope() -> None:
    """D8: ``type = galaxy.project-management.AppointmentCreateEvent``,
    ``subject`` = the appointment id, ``correlationid`` always present,
    ``data.eventId`` == envelope ``id``, **no ``orderid``** (no order tie),
    and the body carries the FULL created resource."""
    from galaxy_common.events import build_envelope

    row = _appointment_row()
    spec = events.appointment_create_spec(row=row, base_path=BASE_PATH)
    envelope = build_envelope(spec, correlation_id="corr-appt-1")
    assert envelope["type"] == "galaxy.project-management.AppointmentCreateEvent"
    assert envelope["source"] == "urn:galaxy:project-management"
    assert envelope["subject"] == row["id"]
    assert envelope["correlationid"] == "corr-appt-1"
    assert "orderid" not in envelope  # D8 — appointments carry no order tie
    assert envelope["id"] == envelope["data"]["eventId"]
    assert envelope["data"]["eventType"] == "AppointmentCreateEvent"
    body = envelope["data"]["event"]["appointment"]
    # The full resource (one definition — the OpenAPI Appointment schema).
    assert body["id"] == row["id"]
    assert body["@type"] == "Appointment"
    assert body["customerProjectId"] == row["customer_project_id"]
    assert body["status"] == "initialized"
    assert body["validFor"]["start"] == "2027-02-10T09:00:00+00:00"
    assert body["relatedParty"] == row["related_party"]


def test_appointment_state_change_envelope() -> None:
    """D8: ``{appointment: {id, status}}`` — mirroring the
    ``MilestoneStateChangeEvent`` shape; no ``orderid``."""
    from galaxy_common.events import build_envelope

    row = _appointment_row(status="confirmed")
    spec = events.appointment_state_change_spec(row=row)
    envelope = build_envelope(spec, correlation_id="corr-appt-2")
    assert envelope["type"] == "galaxy.project-management.AppointmentStateChangeEvent"
    assert envelope["subject"] == row["id"]
    assert "orderid" not in envelope
    assert envelope["id"] == envelope["data"]["eventId"]
    assert envelope["data"]["event"]["appointment"] == {
        "id": row["id"],
        "status": "confirmed",
    }


def test_appointment_outbox_rows_are_same_transaction(dsql: Any) -> None:
    """The create event row commits atomically with the appointment insert —
    and rolls back with it when the transaction aborts (a rejected change
    publishes nothing)."""
    row = _appointment_row()

    def work(conn: Any) -> None:
        repository.insert_appointment(
            conn,
            appointment_id=str(row["id"]),
            project_id=str(row["customer_project_id"]),
            site_id=str(row["site_id"]),
            category=row["category"],
            description=row["description"],
            valid_for_start=row["valid_for_start"],
            valid_for_end=row["valid_for_end"],
            related_party=row["related_party"],
            related_place=row["related_place"],
            related_entity=row["related_entity"],
            transitions=[],
            created_by="user-pm",
        )
        events.write_appointment_create_event(conn, row=row, base_path=BASE_PATH)

    with use_correlation("corr-appt-3"):
        db.transaction(work, provider=deps.get_provider())
    assert len(dsql.tables["project_outbox"]) == 1
    outbox_row = dsql.tables["project_outbox"][0]
    assert outbox_row["event_type"] == "AppointmentCreateEvent"
    assert outbox_row["aggregate_id"] == row["id"]
    assert outbox_row.get("published_at") is None

    # An aborted transaction leaves no outbox row.
    def failing_work(conn: Any) -> None:
        events.write_appointment_state_change_event(conn, row=row)
        raise RuntimeError("abort")

    with use_correlation("corr-appt-4"), pytest.raises(RuntimeError):
        db.transaction(failing_work, provider=deps.get_provider())
    assert len(dsql.tables["project_outbox"]) == 1  # unchanged


def test_appointment_event_rejects_a_secret_payload(dsql: Any) -> None:
    """R10: ``assert_no_secrets`` runs on the full envelope BEFORE the row
    write — a secret-shaped value in the payload is refused fail-closed and
    no row is written."""
    from galaxy_common.secrets import SecretLeakError

    row = _appointment_row(
        related_place={"id": "site-a", "name": "password=SENTINEL-SUPER-SECRET-1"}
    )
    with (
        use_correlation("corr-appt-5"),
        pytest.raises(SecretLeakError),
    ):
        events.write_appointment_create_event(conn=dsql, row=row, base_path=BASE_PATH)
    assert dsql.tables.get("project_outbox", []) == []


def test_appointment_events_never_log_a_secret_or_url(
    dsql: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """R10/R13: the sentinel secret and a presigned-URL-shaped value appear
    in NO log record when the appointment events are written."""
    import logging

    sentinel = "SENTINEL-ENVELOPE-SECRET-abc123"
    presigned = "https://bucket.s3.us-east-2.amazonaws.com/k?X-Amz-Signature=deadbeef"
    row = _appointment_row(description=sentinel)
    with caplog.at_level(logging.DEBUG), use_correlation("corr-appt-6"):
        events.write_appointment_create_event(conn=dsql, row=row, base_path=BASE_PATH)
        events.write_appointment_state_change_event(conn=dsql, row=row)
    log_text = caplog.text
    assert sentinel not in log_text
    assert presigned not in log_text
    assert "X-Amz-Signature" not in log_text


# --------------------------------------------------------------------------
# PM-workspace recall / bypass events (D-RECALL-EVENTS, task 4.6)
# --------------------------------------------------------------------------


def test_recall_publishes_both_event_specs_with_pinned_payloads() -> None:
    """D-RECALL-EVENTS: a recall carries one assignment event (owner null,
    status open, action recalled, actor) and one state event (status open)."""
    from datetime import UTC, datetime

    from galaxy_common.events import build_envelope

    changed_at = datetime(2026, 12, 14, 9, 0, 0, tzinfo=UTC)
    assignment = build_envelope(
        events.project_task_assignment_change_spec(
            task_id="t-1",
            project_id="proj-1",
            action="recalled",
            previous_owner_user_id="pm-1",
            owner_user_id=None,
            status="open",
            actor_user_id="pm-1",
            changed_at=changed_at,
        ),
        correlation_id="corr-recall-1",
    )
    state = build_envelope(
        events.project_task_state_change_spec(row={"id": "t-1", "status": "open"}),
        correlation_id="corr-recall-1",
    )
    assert (
        assignment["type"]
        == "galaxy.project-management.ProjectTaskAssignmentChangeEvent"
    )
    assert assignment["subject"] == "t-1"
    body = assignment["data"]["event"]
    assert body["action"] == "recalled"
    assert body["ownerUserId"] is None
    assert body["status"] == "open"
    assert body["actorUserId"] == "pm-1"
    assert state["type"] == "galaxy.project-management.ProjectTaskStateChangeEvent"
    assert state["subject"] == "t-1"
    assert state["data"]["event"]["projectTask"] == {"id": "t-1", "status": "open"}


def test_task_state_change_event_accepts_bypassed_status() -> None:
    """Contract enum extended: a bypass reports status ``bypassed``."""
    from galaxy_common.events import build_envelope

    envelope = build_envelope(
        events.project_task_state_change_spec(row={"id": "t-1", "status": "bypassed"}),
        correlation_id="corr-bypass-1",
    )
    assert envelope["type"] == "galaxy.project-management.ProjectTaskStateChangeEvent"
    assert envelope["subject"] == "t-1"
    assert envelope["data"]["event"]["projectTask"] == {
        "id": "t-1",
        "status": "bypassed",
    }


def test_recall_events_commit_in_the_same_transaction(dsql: Any) -> None:
    """Both recall outbox rows commit atomically — and roll back together when
    the transaction aborts."""
    from datetime import UTC, datetime

    changed_at = datetime(2026, 12, 14, 9, 0, 0, tzinfo=UTC)

    def write_both(conn: Any) -> None:
        events.write_task_assignment_change_event(
            conn,
            task_id="t-1",
            project_id="proj-1",
            action="recalled",
            previous_owner_user_id="pm-1",
            owner_user_id=None,
            status="open",
            actor_user_id="pm-1",
            changed_at=changed_at,
        )
        events.write_task_state_change_event(conn, row={"id": "t-1", "status": "open"})

    def failing_work(conn: Any) -> None:
        write_both(conn)
        raise RuntimeError("abort")

    with use_correlation("corr-recall-2"), pytest.raises(RuntimeError):
        db.transaction(failing_work, provider=deps.get_provider())
    assert dsql.tables.get("project_outbox", []) == []

    with use_correlation("corr-recall-3"):
        db.transaction(write_both, provider=deps.get_provider())
    rows = dsql.tables["project_outbox"]
    assert len(rows) == 2
    assert {row["event_type"] for row in rows} == {
        "ProjectTaskAssignmentChangeEvent",
        "ProjectTaskStateChangeEvent",
    }


# --------------------------------------------------------------------------
# add-four-date-model (task 4.2): the SiteStateChangeEvent outbox writer and
# the expanded MilestoneStateChangeEvent body — four dates, SLA basis and
# source, derived status and forecastOverridden; never the override reason.
# Every envelope validates against contracts/asyncapi/project-management.yaml.
# --------------------------------------------------------------------------

SITE_ID = "c2d3e4f5-0000-4000-8000-000000000001"
ORDER_ID = "a1b2c3d4-0000-4000-8000-000000000001"
MILESTONE_ID = "d3e4f5a6-0000-4000-8000-000000000001"
CORR = "corr-slip-001"
OVERRIDE_REASON = "SENTINEL-OVERRIDE-REASON-vendor-confirmed"


def _site_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": SITE_ID,
        "customer_project_id": str(uuid.uuid4()),
        "site_code": "site-a",
        "site_name": "Site A",
        "place_ref": {"code": "site-a"},
        "rolled_up_status": "inProgress",
        "requested_date": datetime(2027, 3, 31, tzinfo=UTC),
        "committed_date": datetime(2027, 2, 20, tzinfo=UTC),
        "computed_forecast_date": datetime(2027, 3, 6, tzinfo=UTC),
        "actual_date": None,
        "sla_basis_date": datetime(2027, 2, 20, tzinfo=UTC),
        "sla_basis_source": "committed",
        "site_lead_time_days": 14,
        "derived_status": "atRisk",
        "created_at": None,
        "updated_at": None,
    }
    row.update(overrides)
    return row


def _milestone_four_date_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": MILESTONE_ID,
        "customer_project_id": str(uuid.uuid4()),
        "order_project_id": str(uuid.uuid4()),
        "name": "Order completion",
        "due_date": datetime(2027, 3, 31, tzinfo=UTC),
        "state": "pending",
        "jeopardy": False,
        "jeopardy_reason": None,
        "achieved_at": None,
        "requested_date": datetime(2027, 3, 31, tzinfo=UTC),
        "committed_date": datetime(2027, 2, 20, tzinfo=UTC),
        "computed_forecast_date": datetime(2027, 2, 25, tzinfo=UTC),
        "actual_date": None,
        "sla_basis_date": datetime(2027, 2, 20, tzinfo=UTC),
        "sla_basis_source": "committed",
        "derived_status": "atRisk",
        "forecast_override_date": None,
        "forecast_override_reason": None,
        "forecast_override_actor": None,
        "forecast_override_at": None,
        "created_at": None,
        "updated_at": None,
    }
    row.update(overrides)
    return row


# --------------------------------------------------------------------------
# A focused Draft 2020-12 subset validator for the two message payload schemas
# (the service suite carries no jsonschema dependency). It resolves the
# contract's $refs against project-management.yaml + event-hub.yaml and checks
# the keywords those payloads use: type/const/enum/required/properties/allOf/
# items/minLength/maxLength/minimum/maximum/format.
# --------------------------------------------------------------------------


def _load_asyncapi_docs() -> dict[str, dict[str, Any]]:
    return {
        "project-management.yaml": yaml.safe_load(
            PROJECT_MANAGEMENT_ASYNCAPI.read_text()
        ),
        "event-hub.yaml": yaml.safe_load((ASYNCAPI_DIR / "event-hub.yaml").read_text()),
    }


def _lookup(doc: dict[str, Any], pointer: str) -> Any:
    current: Any = doc
    assert pointer, "empty JSON pointer"
    for part in pointer.split("/"):
        current = current[part.replace("~1", "/").replace("~0", "~")]
    return current


def _resolve_refs(
    node: Any,
    docs: dict[str, dict[str, Any]],
    current: str = "project-management.yaml",
) -> Any:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            file_name, _, fragment = ref.partition("#/")
            target_doc_name = file_name.removeprefix("./") or current
            target = _lookup(docs[target_doc_name], fragment)
            resolved = _resolve_refs(target, docs, target_doc_name)
            siblings = {
                key: _resolve_refs(value, docs, current)
                for key, value in node.items()
                if key != "$ref"
            }
            if isinstance(resolved, dict) and siblings:
                return {**resolved, **siblings}
            return resolved
        return {key: _resolve_refs(value, docs, current) for key, value in node.items()}
    if isinstance(node, list):
        return [_resolve_refs(item, docs, current) for item in node]
    return node


def _message_payload_schema(message_name: str) -> dict[str, Any]:
    docs = _load_asyncapi_docs()
    message = docs["project-management.yaml"]["components"]["messages"][message_name]
    resolved = _resolve_refs(message["payload"], docs)
    assert isinstance(resolved, dict)
    return resolved


def _matches_type(value: Any, type_name: str) -> bool:
    if type_name == "null":
        return value is None
    if type_name == "object":
        return isinstance(value, dict)
    if type_name == "array":
        return isinstance(value, list)
    if type_name == "string":
        return isinstance(value, str)
    if type_name == "boolean":
        return isinstance(value, bool)
    if type_name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if type_name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    raise AssertionError(f"unsupported JSON Schema type: {type_name!r}")


def _validate_schema(
    instance: Any, schema: dict[str, Any], path: str = "$"
) -> list[str]:
    errors: list[str] = []
    for part in schema.get("allOf", []):
        errors.extend(_validate_schema(instance, part, path))
    declared_type = schema.get("type")
    if declared_type is not None:
        allowed = declared_type if isinstance(declared_type, list) else [declared_type]
        if not any(_matches_type(instance, name) for name in allowed):
            errors.append(f"{path}: expected {allowed}, got {instance!r}")
            return errors
    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: expected const {schema['const']!r}, got {instance!r}")
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: {instance!r} not in enum {schema['enum']!r}")
    if isinstance(instance, str):
        if len(instance) < schema.get("minLength", 0):
            errors.append(f"{path}: shorter than minLength {schema['minLength']}")
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            errors.append(f"{path}: longer than maxLength {schema['maxLength']}")
        fmt = schema.get("format")
        if fmt == "uuid":
            try:
                uuid.UUID(instance)
            except ValueError:
                errors.append(f"{path}: not a uuid: {instance!r}")
        elif fmt == "date-time":
            try:
                parsed = datetime.fromisoformat(instance)
            except ValueError:
                errors.append(f"{path}: not a date-time: {instance!r}")
            else:
                if parsed.tzinfo is None:
                    errors.append(f"{path}: date-time without an offset: {instance!r}")
    elif isinstance(instance, int) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            errors.append(f"{path}: below minimum {schema['minimum']}")
        if "maximum" in schema and instance > schema["maximum"]:
            errors.append(f"{path}: above maximum {schema['maximum']}")
    if isinstance(instance, dict):
        for key in schema.get("required", []):
            if key not in instance:
                errors.append(f"{path}: missing required {key!r}")
        for key, sub_schema in (schema.get("properties") or {}).items():
            if key in instance:
                errors.extend(
                    _validate_schema(instance[key], sub_schema, f"{path}.{key}")
                )
    if isinstance(instance, list) and "items" in schema:
        for index, item in enumerate(instance):
            errors.extend(_validate_schema(item, schema["items"], f"{path}[{index}]"))
    return errors


def _assert_envelope_matches_contract(
    envelope: dict[str, Any], message_name: str
) -> None:
    schema = _message_payload_schema(message_name)
    errors = _validate_schema(envelope, schema)
    assert errors == [], "\n".join(errors)


# --------------------------------------------------------------------------
# SiteStateChangeEvent — the outbox writer (task 4.2)
# --------------------------------------------------------------------------


def test_site_state_change_envelope() -> None:
    """``type`` = SiteStateChangeEvent, ``subject`` the site id, populated
    ``correlationid`` and ``orderid`` (order-tied), the body carrying the four
    dates, SLA basis and source, site lead time, derived status and roll-up."""
    row = _site_row()
    spec = events.site_state_change_spec(row=row, order_id=ORDER_ID)
    envelope = build_envelope(spec, correlation_id=CORR)
    assert envelope["type"] == "galaxy.project-management.SiteStateChangeEvent"
    assert envelope["source"] == "urn:galaxy:project-management"
    assert envelope["subject"] == SITE_ID
    assert envelope["correlationid"] == CORR
    assert envelope["orderid"] == ORDER_ID
    assert envelope["id"] == envelope["data"]["eventId"]
    assert envelope["data"]["eventType"] == "SiteStateChangeEvent"
    site = envelope["data"]["event"]["site"]
    assert site["id"] == SITE_ID
    assert site["customerProjectId"] == row["customer_project_id"]
    assert site["requestedDate"] == "2027-03-31T00:00:00+00:00"
    assert site["committedDate"] == "2027-02-20T00:00:00+00:00"
    assert site["forecastDate"] == "2027-03-06T00:00:00+00:00"
    assert site["actualDate"] is None
    assert site["slaBasisDate"] == "2027-02-20T00:00:00+00:00"
    assert site["slaBasisSource"] == "committed"
    assert site["siteLeadTimeDays"] == 14
    assert site["derivedStatus"] == "atRisk"
    assert site["rolledUpStatus"] == "inProgress"
    assert "reason" not in site
    _assert_envelope_matches_contract(envelope, "SiteStateChangeEvent")


def test_site_state_change_envelope_without_order_tie() -> None:
    """``orderid`` is carried only where an order tie exists."""
    row = _site_row()
    envelope = build_envelope(
        events.site_state_change_spec(row=row, order_id=None), correlation_id=CORR
    )
    assert envelope["subject"] == SITE_ID
    assert "orderid" not in envelope
    _assert_envelope_matches_contract(envelope, "SiteStateChangeEvent")


def test_site_state_change_event_is_written_in_callers_transaction(
    dsql: Any,
) -> None:
    """The event row commits atomically with the change (and rolls back with
    it); the writer populates correlationid and the order tie."""
    row = _site_row()
    with use_correlation(CORR):
        outbox = events.write_site_state_change_event(dsql, row=row, order_id=ORDER_ID)
    assert len(dsql.tables["project_outbox"]) == 1
    stored = dsql.tables["project_outbox"][0]
    assert stored["event_type"] == "SiteStateChangeEvent"
    assert stored["aggregate_id"] == SITE_ID
    assert stored.get("published_at") is None
    assert outbox.envelope["correlationid"] == CORR
    assert outbox.envelope["orderid"] == ORDER_ID
    assert outbox.envelope["subject"] == SITE_ID
    assert outbox.envelope["data"]["event"]["site"]["id"] == SITE_ID
    _assert_envelope_matches_contract(outbox.envelope, "SiteStateChangeEvent")

    # An aborted transaction leaves no outbox row (a rejected change publishes
    # nothing — the row rolls back with the change).
    def failing_work(conn: Any) -> None:
        events.write_site_state_change_event(conn, row=row, order_id=ORDER_ID)
        raise RuntimeError("abort")

    with use_correlation("corr-abort"), pytest.raises(RuntimeError):
        db.transaction(failing_work, provider=deps.get_provider())
    assert len(dsql.tables["project_outbox"]) == 1  # unchanged


def test_site_state_change_event_rejects_a_secret_payload(dsql: Any) -> None:
    """``assert_no_secrets`` runs on the full envelope BEFORE the row write —
    a secret-shaped value is refused fail-closed and no row is written."""
    from galaxy_common.secrets import SecretLeakError

    row = _site_row(rolled_up_status="password=SENTINEL-SITE-SECRET-1")
    with use_correlation(CORR), pytest.raises(SecretLeakError):
        events.write_site_state_change_event(dsql, row=row, order_id=ORDER_ID)
    assert dsql.tables.get("project_outbox", []) == []


# --------------------------------------------------------------------------
# MilestoneStateChangeEvent — the expanded four-date body (task 4.2)
# --------------------------------------------------------------------------


def test_milestone_state_change_envelope_carries_four_dates_basis_and_derived_status() -> (
    None
):
    """The expanded body carries the four dates, SLA basis and source, derived
    status and ``forecastOverridden`` only — never the override reason. An
    active override drives ``forecastDate`` (the effective forecast)."""
    row = _milestone_four_date_row(
        forecast_override_date=datetime(2027, 2, 5, tzinfo=UTC),
        forecast_override_reason=OVERRIDE_REASON,
        forecast_override_actor="pm-1",
        forecast_override_at=datetime(2027, 2, 1, tzinfo=UTC),
        derived_status="onTrack",
    )
    envelope = build_envelope(
        events.milestone_state_change_spec(row=row, order_id=ORDER_ID),
        correlation_id=CORR,
    )
    assert envelope["subject"] == MILESTONE_ID
    assert envelope["correlationid"] == CORR
    assert envelope["orderid"] == ORDER_ID
    body = envelope["data"]["event"]["milestone"]
    assert body["id"] == MILESTONE_ID
    assert body["state"] == "pending"
    assert body["requestedDate"] == "2027-03-31T00:00:00+00:00"
    assert body["committedDate"] == "2027-02-20T00:00:00+00:00"
    assert body["forecastDate"] == "2027-02-05T00:00:00+00:00"  # the override wins
    assert body["actualDate"] is None
    assert body["slaBasisDate"] == "2027-02-20T00:00:00+00:00"
    assert body["slaBasisSource"] == "committed"
    assert body["derivedStatus"] == "onTrack"
    assert body["forecastOverridden"] is True
    # The override reason (untrusted free text) never rides the event.
    assert OVERRIDE_REASON not in json.dumps(envelope)
    assert "reason" not in body
    assert "forecastOverrideReason" not in body
    _assert_envelope_matches_contract(envelope, "MilestoneStateChangeEvent")


def test_milestone_state_change_uses_computed_forecast_when_not_overridden() -> None:
    """With no active override, ``forecastDate`` is the computed forecast and
    ``forecastOverridden`` is false."""
    row = _milestone_four_date_row()
    envelope = build_envelope(
        events.milestone_state_change_spec(row=row, order_id=ORDER_ID),
        correlation_id=CORR,
    )
    body = envelope["data"]["event"]["milestone"]
    assert body["forecastDate"] == "2027-02-25T00:00:00+00:00"
    assert body["forecastOverridden"] is False
    _assert_envelope_matches_contract(envelope, "MilestoneStateChangeEvent")


def test_milestone_state_change_requested_and_actual_fall_back_to_retained_columns() -> (
    None
):
    """Legacy/lazy rows carry the retained ``due_date`` (requested) and
    ``achieved_at`` (actual) columns when the new columns are still NULL."""
    row = _milestone_four_date_row(
        state="achieved",
        requested_date=None,
        actual_date=None,
        achieved_at=datetime(2027, 2, 10, tzinfo=UTC),
        derived_status="complete",
    )
    envelope = build_envelope(
        events.milestone_state_change_spec(row=row, order_id=ORDER_ID),
        correlation_id=CORR,
    )
    body = envelope["data"]["event"]["milestone"]
    assert body["requestedDate"] == "2027-03-31T00:00:00+00:00"
    assert body["actualDate"] == "2027-02-10T00:00:00+00:00"
    _assert_envelope_matches_contract(envelope, "MilestoneStateChangeEvent")


def test_milestone_state_change_event_writer_populates_correlation_and_order(
    dsql: Any,
) -> None:
    """The milestone writer runs ``assert_no_secrets`` and carries the active
    correlation id and the milestone's order id."""
    row = _milestone_four_date_row()
    with use_correlation(CORR):
        outbox = events.write_milestone_state_change_event(
            dsql, row=row, order_id=ORDER_ID
        )
    stored = dsql.tables["project_outbox"][0]
    assert stored["event_type"] == "MilestoneStateChangeEvent"
    assert stored["aggregate_id"] == MILESTONE_ID
    assert outbox.envelope["correlationid"] == CORR
    assert outbox.envelope["orderid"] == ORDER_ID
    _assert_envelope_matches_contract(outbox.envelope, "MilestoneStateChangeEvent")


def test_milestone_state_change_event_rejects_a_secret_payload(dsql: Any) -> None:
    """``assert_no_secrets`` guards the expanded milestone envelope too."""
    from galaxy_common.secrets import SecretLeakError

    row = _milestone_four_date_row(
        jeopardy_reason="password=SENTINEL-MILESTONE-SECRET-1"
    )
    with use_correlation(CORR), pytest.raises(SecretLeakError):
        events.write_milestone_state_change_event(dsql, row=row, order_id=ORDER_ID)
    assert dsql.tables.get("project_outbox", []) == []


# --------------------------------------------------------------------------
# assign-projects-through-user-groups (task 4.1): the owner display fields on
# the resource builders and the group-owner pair on the assignment event
# (contracts/asyncapi/project-management.yaml 1.4.0; ADR-0053)
# --------------------------------------------------------------------------


def test_project_to_resource_carries_group_owner_fields() -> None:
    """A group-owned project: ``ownerUserId`` is null (always present), the
    group is the owner, and the label equals the group's name."""
    row = _project_row(owner_user_id=None, owner_group_id="g-1")
    resource = events.project_to_resource(
        row,
        BASE_PATH,
        owner_display_name="Connectivity PMs",
        owner_group_name="Connectivity PMs",
    )
    assert resource["ownerUserId"] is None
    assert resource["ownerGroupId"] == "g-1"
    assert resource["ownerGroupName"] == "Connectivity PMs"
    assert resource["ownerDisplayName"] == "Connectivity PMs"


def test_project_to_resource_group_label_defaults_to_the_group_name() -> None:
    row = _project_row(owner_user_id=None, owner_group_id="g-1")
    resource = events.project_to_resource(
        row, BASE_PATH, owner_group_name="Connectivity PMs"
    )
    assert resource["ownerDisplayName"] == "Connectivity PMs"


def test_project_to_resource_person_owner_carries_display_name_only() -> None:
    row = _project_row(owner_user_id="sub-pm-2", owner_group_id=None)
    resource = events.project_to_resource(
        row, BASE_PATH, owner_display_name="pm-2@example.internal"
    )
    assert resource["ownerUserId"] == "sub-pm-2"
    assert resource["ownerDisplayName"] == "pm-2@example.internal"
    assert "ownerGroupId" not in resource
    assert "ownerGroupName" not in resource


def test_project_to_resource_unassigned_keeps_owner_user_id_null_and_omits_labels() -> (
    None
):
    row = _project_row(owner_user_id=None, owner_group_id=None)
    resource = events.project_to_resource(row, BASE_PATH)
    assert resource["ownerUserId"] is None
    assert "ownerGroupId" not in resource
    assert "ownerGroupName" not in resource
    assert "ownerDisplayName" not in resource


def test_task_to_resource_carries_owner_display_name_when_given() -> None:
    row = {
        "id": str(uuid.uuid4()),
        "customer_project_id": str(uuid.uuid4()),
        "site_id": None,
        "title": "Task",
        "description": None,
        "owner": "sub-pm-2",
        "status": "open",
        "due_date": None,
        "transitions": [],
        "created_at": None,
        "updated_at": None,
    }
    resource = events.task_to_resource(
        row, BASE_PATH, owner_display_name="pm-2@example.internal"
    )
    assert resource["ownerDisplayName"] == "pm-2@example.internal"
    assert resource["owner"] == "sub-pm-2"
    # Without a label the delivered shape is unchanged (no null key emitted).
    bare = events.task_to_resource(row, BASE_PATH)
    assert "ownerDisplayName" not in bare
    assert bare["owner"] == "sub-pm-2"


def test_unassigned_queue_entry_resource_is_unchanged() -> None:
    """``UnassignedQueueEntry`` has no owner to label — the resource carries
    none of the new owner fields even if the row has one."""
    row = _project_row(owner_user_id="pm-1", owner_group_id="g-1")
    resource = events.unassigned_queue_entry_to_resource(row, BASE_PATH)
    assert resource["@type"] == "UnassignedQueueEntry"
    assert "ownerDisplayName" not in resource
    assert "ownerGroupId" not in resource
    assert "ownerGroupName" not in resource


def test_project_assignment_change_event_carries_the_group_owner_pair() -> None:
    """The assignment event body carries the nullable person/group owner pairs
    — group assignment from a person-owned project."""
    assigned_at = datetime(2026, 12, 15, 8, 5, tzinfo=UTC)
    envelope = build_envelope(
        events.project_assignment_change_spec(
            project_id="proj-1",
            customer_external_id="c-1",
            previous_owner_user_id="pm-1",
            previous_owner_group_id=None,
            owner_user_id=None,
            owner_group_id="g-1",
            mode="assign",
            actor_user_id="galaxy-admin",
            assigned_at=assigned_at,
        ),
        correlation_id="corr-group-1",
    )
    assignment = envelope["data"]["event"]["assignment"]
    assert assignment["previousOwnerUserId"] == "pm-1"
    assert assignment["previousOwnerGroupId"] is None
    assert assignment["ownerUserId"] is None
    assert assignment["ownerGroupId"] == "g-1"
    assert assignment["mode"] == "assign"
    assert assignment["actorUserId"] == "galaxy-admin"
    _assert_envelope_matches_contract(envelope, "CustomerProjectAssignmentChangeEvent")


def test_project_assignment_change_event_claim_from_group_carries_null_person_pair() -> (
    None
):
    assigned_at = datetime(2026, 12, 15, 9, 10, tzinfo=UTC)
    envelope = build_envelope(
        events.project_assignment_change_spec(
            project_id="proj-1",
            customer_external_id="c-1",
            previous_owner_user_id=None,
            previous_owner_group_id="g-1",
            owner_user_id="pm-2",
            owner_group_id=None,
            mode="claim",
            actor_user_id="pm-2",
            assigned_at=assigned_at,
        ),
        correlation_id="corr-group-2",
    )
    assignment = envelope["data"]["event"]["assignment"]
    assert assignment["previousOwnerUserId"] is None
    assert assignment["previousOwnerGroupId"] == "g-1"
    assert assignment["ownerUserId"] == "pm-2"
    assert assignment["ownerGroupId"] is None
    _assert_envelope_matches_contract(envelope, "CustomerProjectAssignmentChangeEvent")


def test_project_assignment_change_event_carries_ids_and_mode_only() -> None:
    """The payload carries ids and mode — never a display name or an email."""
    assigned_at = datetime(2026, 12, 15, 8, 5, tzinfo=UTC)
    envelope = build_envelope(
        events.project_assignment_change_spec(
            project_id="proj-1",
            customer_external_id="c-1",
            previous_owner_user_id=None,
            previous_owner_group_id="g-1",
            owner_user_id=None,
            owner_group_id="g-2",
            mode="transfer",
            actor_user_id="galaxy-admin",
            assigned_at=assigned_at,
        ),
        correlation_id="corr-group-3",
    )
    text = json.dumps(envelope)
    assert "@example.internal" not in text
    assert "Connectivity PMs" not in text
    assert set(envelope["data"]["event"]["assignment"]) == {
        "previousOwnerUserId",
        "previousOwnerGroupId",
        "ownerUserId",
        "ownerGroupId",
        "mode",
        "actorUserId",
        "assignedAt",
    }


def test_write_assignment_change_event_forwards_group_owner_fields(dsql: Any) -> None:
    assigned_at = datetime(2026, 12, 15, 8, 5, tzinfo=UTC)
    with use_correlation("corr-group-4"):
        outbox = events.write_project_assignment_change_event(
            dsql,
            project_id="proj-1",
            customer_external_id="c-1",
            previous_owner_user_id=None,
            previous_owner_group_id="g-1",
            owner_user_id=None,
            owner_group_id="g-2",
            mode="transfer",
            actor_user_id="galaxy-admin",
            assigned_at=assigned_at,
        )
    stored = dsql.tables["project_outbox"][0]
    assert stored["event_type"] == "CustomerProjectAssignmentChangeEvent"
    assert stored["aggregate_id"] == "proj-1"
    assignment = outbox.envelope["data"]["event"]["assignment"]
    assert assignment["ownerGroupId"] == "g-2"
    assert assignment["previousOwnerGroupId"] == "g-1"
    assert assignment["ownerUserId"] is None
    assert assignment["previousOwnerUserId"] is None
    _assert_envelope_matches_contract(
        outbox.envelope, "CustomerProjectAssignmentChangeEvent"
    )


# --------------------------------------------------------------------------
# D-1 — psycopg uuid.UUID values must be strings at every resource/event
# boundary (the local PostgreSQL integration suite returns uuid.UUID for the
# uuid columns; JSON serialization fails on a raw UUID)
# --------------------------------------------------------------------------


def test_project_to_resource_stringifies_a_uuid_group_owner() -> None:
    """``project_customer_project.owner_group_id`` is a uuid column: psycopg
    returns uuid.UUID, and ``CustomerProject.ownerGroupId`` must be a string in
    the JSON response."""
    group_id = uuid.uuid4()
    row = _project_row(owner_user_id=None, owner_group_id=group_id)
    resource = events.project_to_resource(
        row,
        BASE_PATH,
        owner_display_name="Connectivity PMs",
        owner_group_name="Connectivity PMs",
    )
    assert resource["ownerGroupId"] == str(group_id)
    assert isinstance(resource["ownerGroupId"], str)
    assert resource["ownerGroupName"] == "Connectivity PMs"
    assert json.loads(json.dumps(resource))["ownerGroupId"] == str(group_id)


def test_project_assignment_change_event_stringifies_uuid_group_ids() -> None:
    """The assignment event's / outbox payload's ids come from uuid columns
    (project id, previousOwnerGroupId, ownerGroupId): the envelope must retain
    the same string values and serialize to JSON."""
    assigned_at = datetime(2026, 12, 15, 8, 5, tzinfo=UTC)
    project_id = uuid.uuid4()
    previous_group = uuid.uuid4()
    owner_group = uuid.uuid4()
    envelope = build_envelope(
        events.project_assignment_change_spec(
            project_id=str(project_id),
            customer_external_id="c-1",
            previous_owner_user_id=None,
            previous_owner_group_id=previous_group,
            owner_user_id=None,
            owner_group_id=owner_group,
            mode="transfer",
            actor_user_id="galaxy-admin",
            assigned_at=assigned_at,
        ),
        correlation_id="corr-uuid-group-1",
    )
    assignment = envelope["data"]["event"]["assignment"]
    assert assignment["previousOwnerGroupId"] == str(previous_group)
    assert assignment["ownerGroupId"] == str(owner_group)
    assert isinstance(assignment["previousOwnerGroupId"], str)
    assert isinstance(assignment["ownerGroupId"], str)
    assert json.loads(json.dumps(envelope))["subject"] == str(project_id)


def test_write_assignment_change_event_stringifies_uuid_group_ids(dsql: Any) -> None:
    """The transactional outbox row is built inside the caller's transaction:
    raw uuid.UUID owner ids must serialize to strings in the stored envelope."""
    assigned_at = datetime(2026, 12, 15, 8, 5, tzinfo=UTC)
    project_id = uuid.uuid4()
    previous_group = uuid.uuid4()
    owner_group = uuid.uuid4()
    with use_correlation("corr-uuid-group-2"):
        outbox = events.write_project_assignment_change_event(
            dsql,
            project_id=str(project_id),
            customer_external_id="c-1",
            previous_owner_user_id=None,
            previous_owner_group_id=previous_group,
            owner_user_id=None,
            owner_group_id=owner_group,
            mode="transfer",
            actor_user_id="galaxy-admin",
            assigned_at=assigned_at,
        )
    stored = dsql.tables["project_outbox"][0]
    assert stored["aggregate_id"] == str(project_id)
    assignment = outbox.envelope["data"]["event"]["assignment"]
    assert assignment["ownerGroupId"] == str(owner_group)
    assert assignment["previousOwnerGroupId"] == str(previous_group)
    assert isinstance(assignment["ownerGroupId"], str)
    assert isinstance(assignment["previousOwnerGroupId"], str)
    _assert_envelope_matches_contract(
        outbox.envelope, "CustomerProjectAssignmentChangeEvent"
    )
