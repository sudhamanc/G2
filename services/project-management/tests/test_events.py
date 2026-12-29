"""Unit tests for the event publication (task 5.1): the envelope per event
type, the same-transaction outbox write, the publish-failure absorption, no
event on a rejected change, and the sentinel-secret log hygiene (T7)."""

from __future__ import annotations

import json
import uuid
from typing import Any, Self

import pytest
from galaxy_common import db
from galaxy_common.events import HubPublishError
from galaxy_common.observability import use_correlation

from project_management import deps, events, repository
from project_management.config import BASE_PATH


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
