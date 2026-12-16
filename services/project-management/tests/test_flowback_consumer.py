"""The flowback consumer tests (add-appointment-flowback, tasks 7.1/7.2;
design › LLD Entry 2). The dedupe-claim branch, the ingestion transaction
(resolution, match-first, the policy), the rejection audit and the
announcement events (exactly-once create, one per applied state change, the
carried correlation id, zero on re-apply/rejection/reschedule)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import ASSIGNED_CUSTOMER, PM
from galaxy_common import db

from project_management import deps, flowback_consumer, repository

CREATE_TYPE = "galaxy.integration-hub.AppointmentCreateEvent"
STATE_CHANGE_TYPE = "galaxy.integration-hub.AppointmentStateChangeEvent"

CORR = "corr-inbound-1"
SYSTEM_ID = "ext-sched"
EXTERNAL_REF = "ext-appt-1"


def _envelope(
    event_type: str,
    *,
    event_id: str | None = None,
    body: dict[str, Any] | None = None,
    correlationid: str = CORR,
    systemid: str = SYSTEM_ID,
    externalid: str = EXTERNAL_REF,
) -> dict[str, Any]:
    """An EventBridge event JSON whose ``detail`` is the hub CloudEvents
    envelope (the delivered consumer's message shape)."""
    event_id = event_id or str(uuid.uuid4())
    envelope: dict[str, Any] = {
        "specversion": "1.0",
        "id": event_id,
        "source": "urn:galaxy:integration-hub",
        "type": event_type,
        "subject": externalid,
        "datacontenttype": "application/json",
        "correlationid": correlationid,
        "systemid": systemid,
        "externalid": externalid,
        "data": {
            "eventId": event_id,
            "eventTime": "2026-12-16T00:00:00+00:00",
            "eventType": event_type.rsplit(".", 1)[-1],
            "correlationId": correlationid,
            "event": body
            or {
                "appointment": {
                    "externalRef": EXTERNAL_REF,
                    "category": "siteSurvey",
                    "validFor": {
                        "start": "2027-02-10T09:00:00Z",
                        "end": "2027-02-10T11:00:00Z",
                    },
                    "relatedParty": [
                        {"id": "eng-1", "role": "field engineer", "name": "Eng One"}
                    ],
                    "relatedPlace": {"id": "site-a", "name": "Site A"},
                },
                "projectRef": "PROJ",  # replaced by the fixture's project id
                "siteRef": "site-a",
                "notificationId": "notif-1",
            },
        },
    }
    return {"detail": envelope}


def _record(body: Any, message_id: str = "m-1", attempt: int = 1) -> dict[str, Any]:
    return {
        "messageId": message_id,
        "body": json.dumps(body),
        "attributes": {"approximateReceiveCount": str(attempt)},
    }


@pytest.fixture
def project(dsql: Any) -> dict[str, Any]:
    """A project of the assigned customer (c-1) with site ``site-a``."""

    def work(conn: Any) -> dict[str, Any]:
        row = repository.insert_manual_project(
            conn,
            project_id=str(uuid.uuid4()),
            customer_external_id=ASSIGNED_CUSTOMER,
            name="Acme rollout",
            description=None,
        )
        site, _ = repository.find_or_create_site(
            conn,
            project_id=str(row["id"]),
            site_code="site-a",
            site_name="Site A",
            place_ref={"code": "site-a"},
        )
        return {"project": row, "site": site}

    return db.transaction(work, provider=deps.get_provider())


def _create_envelope(project_id: str, **kwargs: Any) -> dict[str, Any]:
    envelope = _envelope(CREATE_TYPE, **kwargs)
    envelope["detail"]["data"]["event"]["projectRef"] = project_id
    return envelope


def _state_envelope(
    project_id: str, status: str, *, event_id: str | None = None, **kwargs: Any
) -> dict[str, Any]:
    envelope = _envelope(STATE_CHANGE_TYPE, event_id=event_id, **kwargs)
    event = envelope["detail"]["data"]["event"]
    event["projectRef"] = project_id
    event["appointment"]["status"] = status
    # A state signal carries no reschedule fields.
    event["appointment"].pop("validFor", None)
    event["appointment"].pop("relatedParty", None)
    event["appointment"].pop("relatedPlace", None)
    return envelope


def _appointments(dsql: Any) -> list[dict[str, Any]]:
    return dsql.tables.get("project_appointment", [])


def _rejections(dsql: Any) -> list[dict[str, Any]]:
    return dsql.tables.get("project_flowback_rejection", [])


def _outbox(dsql: Any) -> list[dict[str, Any]]:
    return dsql.tables.get("project_outbox", [])


# --------------------------------------------------------------------------
# 7.1 — the ingestion transaction
# --------------------------------------------------------------------------


def test_create_notification_creates_the_appointment(
    project: Any, dsql: Any, dedupe: Any, publisher: Any
) -> None:
    """The spec's flowback leg: a create notification ingests one record with
    source attribution + the announced create event."""
    project_id = str(project["project"]["id"])
    response = flowback_consumer.handler(
        {"Records": [_record(_create_envelope(project_id))]}, None
    )
    assert response == {"batchItemFailures": []}
    rows = _appointments(dsql)
    assert len(rows) == 1
    row = rows[0]
    assert row["source"] == "external"
    assert row["source_system_id"] == SYSTEM_ID
    assert row["source_external_ref"] == EXTERNAL_REF
    assert row["status"] == "initialized"
    assert row["created_by"] == f"system:{SYSTEM_ID}"
    assert row["category"] == "siteSurvey"
    # 7.2: exactly one AppointmentCreateEvent, appointment id as subject.
    assert len(publisher.published) == 1
    envelope = publisher.published[0]
    assert envelope["type"] == "galaxy.project-management.AppointmentCreateEvent"
    assert envelope["source"] == "urn:galaxy:project-management"
    assert envelope["subject"] == row["id"]
    assert "orderid" not in envelope
    assert envelope["data"]["event"]["appointment"]["sourceExternalRef"] == EXTERNAL_REF


def test_duplicate_event_id_acks_with_no_effect(
    project: Any, dsql: Any, dedupe: Any, publisher: Any
) -> None:
    """Task 7.1 verify: a duplicate eventId acks with no effect."""
    project_id = str(project["project"]["id"])
    event_id = str(uuid.uuid4())
    first = flowback_consumer.handler(
        {"Records": [_record(_create_envelope(project_id, event_id=event_id))]}, None
    )
    assert first == {"batchItemFailures": []}
    assert len(_appointments(dsql)) == 1
    second = flowback_consumer.handler(
        {"Records": [_record(_create_envelope(project_id, event_id=event_id))]}, None
    )
    assert second == {"batchItemFailures": []}
    # No second record, no second event.
    assert len(_appointments(dsql)) == 1
    assert len(publisher.published) == 1


def test_redelivery_with_a_fresh_event_id_updates_never_double_creates(
    project: Any, dsql: Any, dedupe: Any, publisher: Any
) -> None:
    """Task 7.1 verify: a redelivery with a **fresh** eventId still updates
    (the match backstop), never double-creates."""
    project_id = str(project["project"]["id"])
    flowback_consumer.handler(
        {"Records": [_record(_create_envelope(project_id))]}, None
    )
    assert len(_appointments(dsql)) == 1
    # A fresh eventId carrying a state change → the match finds the record.
    response = flowback_consumer.handler(
        {
            "Records": [
                _record(
                    _state_envelope(project_id, "confirmed", event_id=str(uuid.uuid4()))
                )
            ]
        },
        None,
    )
    assert response == {"batchItemFailures": []}
    rows = _appointments(dsql)
    assert len(rows) == 1  # never double-created
    assert rows[0]["status"] == "confirmed"
    # One state-change event announced (7.2).
    state_events = [
        e
        for e in publisher.published
        if e["type"] == "galaxy.project-management.AppointmentStateChangeEvent"
    ]
    assert len(state_events) == 1
    assert state_events[0]["data"]["event"]["appointment"]["status"] == "confirmed"


def test_unknown_project_is_rejected_and_audited(
    project: Any, dsql: Any, dedupe: Any, publisher: Any
) -> None:
    """The spec's "Notification for an unknown project is rejected and
    audited": nothing created, one rejection row, ack, no announcement."""
    envelope = _create_envelope("not-a-uuid")  # unresolvable projectRef
    response = flowback_consumer.handler({"Records": [_record(envelope)]}, None)
    assert response == {"batchItemFailures": []}  # permanent — acked
    assert not _appointments(dsql)
    rejections = _rejections(dsql)
    assert len(rejections) == 1
    assert rejections[0]["reason_code"] == "project-unresolvable"
    assert rejections[0]["reason_message"]
    assert rejections[0]["correlation_id"] == CORR
    assert rejections[0]["customer_project_id"] is None
    assert not publisher.published  # no announcement


def test_unknown_site_is_rejected_and_audited(
    project: Any, dsql: Any, dedupe: Any, publisher: Any
) -> None:
    """siteRef present but not belonging to the project → site-unresolvable."""
    project_id = str(project["project"]["id"])
    envelope = _create_envelope(project_id)
    envelope["detail"]["data"]["event"]["siteRef"] = "site-unknown"
    response = flowback_consumer.handler({"Records": [_record(envelope)]}, None)
    assert response == {"batchItemFailures": []}
    assert not _appointments(dsql)
    rejections = _rejections(dsql)
    assert len(rejections) == 1
    assert rejections[0]["reason_code"] == "site-unresolvable"
    assert rejections[0]["customer_project_id"] == project_id
    assert not publisher.published


def test_backward_transition_is_refused_and_recorded(
    project: Any, dsql: Any, dedupe: Any, publisher: Any
) -> None:
    """The spec's "Backward state transition is refused and recorded": the
    record is unchanged, the rejection audited, acked, nothing published."""
    project_id = str(project["project"]["id"])
    # Ingest a create, then complete it.
    flowback_consumer.handler(
        {"Records": [_record(_create_envelope(project_id))]}, None
    )
    flowback_consumer.handler(
        {
            "Records": [
                _record(
                    _state_envelope(project_id, "confirmed", event_id=str(uuid.uuid4()))
                )
            ]
        },
        None,
    )
    flowback_consumer.handler(
        {
            "Records": [
                _record(
                    _state_envelope(project_id, "completed", event_id=str(uuid.uuid4()))
                )
            ]
        },
        None,
    )
    rows = _appointments(dsql)
    assert rows[0]["status"] == "completed"
    published_before = len(publisher.published)
    # A backward notification (completed → confirmed) is refused.
    response = flowback_consumer.handler(
        {
            "Records": [
                _record(
                    _state_envelope(project_id, "confirmed", event_id=str(uuid.uuid4()))
                )
            ]
        },
        None,
    )
    assert response == {"batchItemFailures": []}
    assert _appointments(dsql)[0]["status"] == "completed"  # unchanged
    rejections = _rejections(dsql)
    assert len(rejections) == 1
    assert rejections[0]["reason_code"] == "state-transition-not-allowed"
    # No new announcement (the create + confirm + completed = 3 events).
    assert len(publisher.published) == published_before


def test_malformed_envelope_is_a_permanent_ack(
    project: Any, dsql: Any, dedupe: Any, publisher: Any
) -> None:
    response = flowback_consumer.handler(
        {"Records": [_record({"not": "an envelope"})]}, None
    )
    assert response == {"batchItemFailures": []}
    assert not _appointments(dsql)


def test_unknown_hub_type_is_deduped_and_logged(
    project: Any, dsql: Any, dedupe: Any, publisher: Any
) -> None:
    """Any other ``galaxy.integration-hub.*`` type → dedupe + log, no
    behavior (the listener query future-proofs the channel)."""
    envelope = _envelope("galaxy.integration-hub.SomeFutureEvent")
    response = flowback_consumer.handler({"Records": [_record(envelope)]}, None)
    assert response == {"batchItemFailures": []}
    assert not _appointments(dsql)
    assert not _rejections(dsql)
    assert not publisher.published


def test_transient_failure_releases_the_claim_and_reports_the_item(
    project: Any, dsql: Any, dedupe: Any, publisher: Any
) -> None:
    """A transient failure (DSQL unavailable) releases the claim and reports
    the batch item failure → SQS redelivery → DLQ after 5."""
    project_id = str(project["project"]["id"])
    dsql._fail_on = "INSERT INTO project_appointment"
    response = flowback_consumer.handler(
        {"Records": [_record(_create_envelope(project_id))]}, None
    )
    assert len(response["batchItemFailures"]) == 1
    # The claim was released — a post-fix redrive reprocesses.
    claims = dedupe.tables["galaxy-event-dedupe"].claims
    assert not claims


# --------------------------------------------------------------------------
# 7.2 — the announcement events
# --------------------------------------------------------------------------


def test_first_ingestion_publishes_a_create_event_once(
    project: Any, dsql: Any, dedupe: Any, publisher: Any
) -> None:
    """The spec's "First ingestion publishes a create event once": exactly
    one AppointmentCreateEvent; re-applying publishes none."""
    project_id = str(project["project"]["id"])
    flowback_consumer.handler(
        {"Records": [_record(_create_envelope(project_id))]}, None
    )
    create_events = [
        e
        for e in publisher.published
        if e["type"] == "galaxy.project-management.AppointmentCreateEvent"
    ]
    assert len(create_events) == 1
    # Re-apply with a fresh eventId (match-first → no-op): no second event.
    flowback_consumer.handler(
        {"Records": [_record(_create_envelope(project_id))]}, None
    )
    create_events = [
        e
        for e in publisher.published
        if e["type"] == "galaxy.project-management.AppointmentCreateEvent"
    ]
    assert len(create_events) == 1


def test_completion_applies_publishes_one_state_change_event_with_carried_correlation(
    project: Any, dsql: Any, dedupe: Any, publisher: Any
) -> None:
    """The spec's "External completion publishes a state-change event":
    exactly one event, appointment id as subject, ``completed`` payload, the
    inbound correlation id carried (D9)."""
    project_id = str(project["project"]["id"])
    flowback_consumer.handler(
        {"Records": [_record(_create_envelope(project_id))]}, None
    )
    flowback_consumer.handler(
        {
            "Records": [
                _record(
                    _state_envelope(
                        project_id,
                        "confirmed",
                        event_id=str(uuid.uuid4()),
                        correlationid="corr-confirmed",
                    )
                )
            ]
        },
        None,
    )
    flowback_consumer.handler(
        {
            "Records": [
                _record(
                    _state_envelope(
                        project_id,
                        "completed",
                        event_id=str(uuid.uuid4()),
                        correlationid=CORR,
                    )
                )
            ]
        },
        None,
    )
    row = _appointments(dsql)[0]
    assert row["status"] == "completed"
    assert row["completed_at"] is not None  # the delivered timestamp column
    state_events = [
        e
        for e in publisher.published
        if e["type"] == "galaxy.project-management.AppointmentStateChangeEvent"
    ]
    # One for confirmed, one for completed.
    assert len(state_events) == 2
    completed = state_events[-1]
    assert completed["subject"] == row["id"]
    assert completed["data"]["event"]["appointment"]["status"] == "completed"
    # D9: the inbound event's correlation id is carried.
    assert completed["correlationid"] == CORR
    assert completed["data"]["correlationId"] == CORR


@pytest.mark.parametrize(
    "reason_code",
    [
        "project-unresolvable",
        "site-unresolvable",
        "initial-state-not-allowed",
        "state-transition-not-allowed",
        "terminal-reschedule-not-allowed",
    ],
)
def test_rejected_flowbacks_publish_nothing(
    project: Any,
    dsql: Any,
    dedupe: Any,
    publisher: Any,
    reason_code: str,
) -> None:
    """The spec's "Rejected flowback publishes nothing": zero outbox rows on
    every rejection branch (parameterized over the closed reason set)."""
    project_id = str(project["project"]["id"])
    if reason_code == "project-unresolvable":
        envelope = _create_envelope("not-a-uuid")
    elif reason_code == "site-unresolvable":
        envelope = _create_envelope(project_id)
        envelope["detail"]["data"]["event"]["siteRef"] = "site-unknown"
    elif reason_code == "initial-state-not-allowed":
        # A create notification reporting a terminal initial state.
        envelope = _create_envelope(project_id)
        envelope["detail"]["data"]["event"]["appointment"]["status"] = "completed"
    elif reason_code == "state-transition-not-allowed":
        # Ingest + complete, then a backward notification.
        flowback_consumer.handler(
            {"Records": [_record(_create_envelope(project_id))]}, None
        )
        publisher.published.clear()
        _outbox(dsql).clear()
        envelope = _state_envelope(project_id, "confirmed", event_id=str(uuid.uuid4()))
        # First move the record to completed through the policy-legal path.
        flowback_consumer.handler(
            {
                "Records": [
                    _record(
                        _state_envelope(
                            project_id, "completed", event_id=str(uuid.uuid4())
                        )
                    )
                ]
            },
            None,
        )
        publisher.published.clear()
        _outbox(dsql).clear()
    else:  # terminal-reschedule-not-allowed
        flowback_consumer.handler(
            {"Records": [_record(_create_envelope(project_id))]}, None
        )
        flowback_consumer.handler(
            {
                "Records": [
                    _record(
                        _state_envelope(
                            project_id, "completed", event_id=str(uuid.uuid4())
                        )
                    )
                ]
            },
            None,
        )
        publisher.published.clear()
        _outbox(dsql).clear()
        envelope = _state_envelope(project_id, "confirmed", event_id=str(uuid.uuid4()))
        # A reschedule (window change) on the terminal record.
        event = envelope["detail"]["data"]["event"]
        event["appointment"]["validFor"] = {
            "start": "2027-02-12T09:00:00Z",
            "end": "2027-02-12T11:00:00Z",
        }
        event["appointment"].pop("status", None)

    response = flowback_consumer.handler({"Records": [_record(envelope)]}, None)
    assert response == {"batchItemFailures": []}
    rejections = _rejections(dsql)
    assert any(r["reason_code"] == reason_code for r in rejections), rejections
    # Zero outbox rows for the rejected delivery.
    assert not _outbox(dsql)
    assert not publisher.published


def test_applied_reschedule_publishes_nothing(
    project: Any, dsql: Any, dedupe: Any, publisher: Any
) -> None:
    """D9: an applied reschedule publishes nothing (neither a first ingestion
    nor a state change). A reschedule arrives as an update-kind notification
    (the hub publishes it as AppointmentStateChangeEvent)."""
    project_id = str(project["project"]["id"])
    flowback_consumer.handler(
        {"Records": [_record(_create_envelope(project_id))]}, None
    )
    publisher.published.clear()
    _outbox(dsql).clear()
    # An update notification with a fresh window and no state signal.
    envelope = _envelope(STATE_CHANGE_TYPE, event_id=str(uuid.uuid4()))
    event = envelope["detail"]["data"]["event"]
    event["projectRef"] = project_id
    event["appointment"]["validFor"] = {
        "start": "2027-02-12T09:00:00Z",
        "end": "2027-02-12T11:00:00Z",
    }
    event["appointment"].pop("status", None)
    response = flowback_consumer.handler({"Records": [_record(envelope)]}, None)
    assert response == {"batchItemFailures": []}
    assert not _outbox(dsql)
    assert not publisher.published
    row = _appointments(dsql)[0]
    assert row["valid_for_start"] == datetime(2027, 2, 12, 9, 0, tzinfo=UTC)


# --------------------------------------------------------------------------
# Spec-scenario legs the build left to the test stage (task 9.3): the
# read-visibility of an applied reschedule and the cancellation's effect on
# the upcoming view (the delivered reports selection).
# --------------------------------------------------------------------------


def test_external_reschedule_is_visible_in_the_subsequent_list(
    project: Any,
    dsql: Any,
    dedupe: Any,
    publisher: Any,
    as_caller: Any,
    vp: Any,
) -> None:
    """The spec's "External reschedule is visible without re-entry": a
    confirmed external appointment rescheduled to a new window shows the new
    window on the next list read (D7's confirmed-reschedule rule) — the
    record and the read path agree without manual refresh."""
    from galaxy_common.testing import make_api_event

    from project_management import reads
    from project_management.config import BASE_PATH

    as_caller(PM)
    project_id = str(project["project"]["id"])
    # Ingest, then move to confirmed (the spec's GIVEN state).
    flowback_consumer.handler(
        {"Records": [_record(_create_envelope(project_id))]}, None
    )
    flowback_consumer.handler(
        {
            "Records": [
                _record(
                    _state_envelope(project_id, "confirmed", event_id=str(uuid.uuid4()))
                )
            ]
        },
        None,
    )
    # The reschedule: a new window, no state signal.
    envelope = _envelope(STATE_CHANGE_TYPE, event_id=str(uuid.uuid4()))
    event = envelope["detail"]["data"]["event"]
    event["projectRef"] = project_id
    event["appointment"]["validFor"] = {
        "start": "2027-02-12T09:00:00Z",
        "end": "2027-02-12T11:00:00Z",
    }
    event["appointment"].pop("status", None)
    response = flowback_consumer.handler({"Records": [_record(envelope)]}, None)
    assert response == {"batchItemFailures": []}

    # The subsequent list returns the new time window.
    listing = reads.list_appointment_handler(
        make_api_event(
            method="GET",
            path=f"{BASE_PATH}/appointment",
            query_string=f"customerProjectId={project_id}",
        ),
        None,
    )
    assert listing["statusCode"] == 200
    items = json.loads(listing["body"])
    assert len(items) == 1
    item = items[0]
    assert item["status"] == "confirmed"
    assert item["validFor"]["start"] == "2027-02-12T09:00:00+00:00"
    assert item["validFor"]["end"] == "2027-02-12T11:00:00+00:00"
    assert item["source"] == "external"
    assert item["sourceSystemId"] == SYSTEM_ID
    assert item["sourceExternalRef"] == EXTERNAL_REF


def test_external_cancellation_flows_back_and_leaves_the_upcoming_view(
    project: Any, dsql: Any, dedupe: Any, publisher: Any
) -> None:
    """The spec's "External cancellation removes it from upcoming
    appointments": the record reports ``cancelled`` with a cancellation
    timestamp, and the delivered upcoming selection (the project view's
    upcoming section) no longer includes it."""
    from project_management import reports

    project_id = str(project["project"]["id"])
    flowback_consumer.handler(
        {"Records": [_record(_create_envelope(project_id))]}, None
    )
    flowback_consumer.handler(
        {
            "Records": [
                _record(
                    _state_envelope(project_id, "confirmed", event_id=str(uuid.uuid4()))
                )
            ]
        },
        None,
    )
    now = datetime(2026, 12, 16, tzinfo=UTC)  # before the 2027 window
    # Before the cancellation the confirmed appointment IS upcoming.
    upcoming_before = reports.select_upcoming_appointments(
        project_id=project_id, appointment_rows=_appointments(dsql), now=now
    )
    assert [a.id for a in upcoming_before] == [_appointments(dsql)[0]["id"]]

    # The external system reports the appointment cancelled.
    response = flowback_consumer.handler(
        {
            "Records": [
                _record(
                    _state_envelope(project_id, "cancelled", event_id=str(uuid.uuid4()))
                )
            ]
        },
        None,
    )
    assert response == {"batchItemFailures": []}
    row = _appointments(dsql)[0]
    assert row["status"] == "cancelled"
    assert row["cancelled_at"] is not None  # the delivered timestamp column
    # It no longer appears as an upcoming appointment in the project view.
    upcoming_after = reports.select_upcoming_appointments(
        project_id=project_id, appointment_rows=_appointments(dsql), now=now
    )
    assert upcoming_after == []
    # The applied state change announced exactly one state-change event.
    state_events = [
        e
        for e in publisher.published
        if e["type"] == "galaxy.project-management.AppointmentStateChangeEvent"
    ]
    assert len(state_events) == 2  # confirmed + cancelled
    assert state_events[-1]["data"]["event"]["appointment"]["status"] == "cancelled"
