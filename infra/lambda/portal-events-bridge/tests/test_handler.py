"""Unit tests for the portal events bridge (add-pm-assignment-and-checklists
task 11.4; design › UI › Live updates; design › Integration › AppSync Events
bridge; threat-model TM-1/B4).

No AWS, no network: the Secrets Manager reader and the AppSync Events HTTP
publish transport are injected fakes. The tests prove:

- the event-type filter includes the three new PM-workspace event types plus
  the delivered ``ProjectTaskStateChangeEvent`` (recall/bypass) and the
  delivered project-management events;
- an assignment event routes to ``/projects/{projectId}`` and to both owners'
  ``/users/{userId}/followups`` (the new and the previous owner only — never
  the actor unless they are an owner);
- a task-assignment event routes to the project channel and both owners'
  follow-ups (a recall routes only the previous owner — the null new owner is
  skipped);
- a checklist event routes to ``/projects/{projectId}`` ONLY (no checklist-item
  follow-up routing);
- the delivered project-management events route to ``/projects/{projectId}``
  from their payload's project id, and unknown / other-component events are
  ignored (acked, no publish, no failure);
- a batch is processed with per-message failure reporting
  (``batchItemFailures`` on publish failure; malformed records acked
  permanently) — recall's two events in one batch share the project channel;
- the AppSync Events publisher posts the documented HTTP payload
  ``{"channel": ..., "events": ["<json>"]}`` to the endpoint with the
  ``x-api-key`` read at runtime from Secrets Manager, cached in memory only,
  and never logged.
"""

from __future__ import annotations

import json
from typing import Any

import galaxy_portal_events_bridge.handler as handler_mod
import pytest
from galaxy_portal_events_bridge.handler import (
    FOLLOWUPS_CHANNEL_TEMPLATE,
    FOLLOWUPS_OWNER_EVENT_TYPES,
    PROJECT_CHANNEL_TEMPLATE,
    ROUTED_EVENT_TYPES,
    AppSyncEventsPublisher,
    build_publisher,
    channels_for_event,
    lambda_handler,
    payload_for_event,
    process_records,
)

SECRET_NAME = "galaxy/dev/appsync/events-api-key"
API_KEY_VALUE = "sentinel-events-api-key-value-do-not-log"
ENDPOINT = "https://events-api.example.com/event"


def envelope(
    event_type: str,
    *,
    subject: str,
    event: dict[str, Any],
    source: str = "urn:galaxy:project-management",
) -> dict[str, Any]:
    """A CloudEvents 1.0 envelope for one project-management event."""
    event_id = "11111111-1111-4111-8111-111111111111"
    return {
        "specversion": "1.0",
        "id": event_id,
        "source": source,
        "type": f"galaxy.project-management.{event_type}",
        "subject": subject,
        "datacontenttype": "application/json",
        "correlationid": "corr-test-1",
        "data": {
            "eventId": event_id,
            "eventTime": "2026-12-26T10:00:00Z",
            "eventType": event_type,
            "correlationId": "corr-test-1",
            "event": event,
        },
    }


def sqs_record(
    message_id: str, detail: dict[str, Any] | None, *, raw_body: str | None = None
) -> dict[str, Any]:
    """One SQS record whose body is the EventBridge JSON wrapping ``detail``."""
    if raw_body is not None:
        body = raw_body
    else:
        body = json.dumps(
            {
                "version": "0",
                "id": "eb-1",
                "detail-type": (detail or {}).get("type", ""),
                "source": (detail or {}).get("source", ""),
                "detail": detail,
            }
        )
    return {
        "messageId": message_id,
        "body": body,
        "attributes": {"approximateReceiveCount": "1"},
    }


class FakePublisher:
    """Records every publish call; optionally raises for a given channel."""

    def __init__(self, *, fail_on: set[str] | None = None) -> None:
        self.published: list[tuple[str, dict[str, Any]]] = []
        self.fail_on = fail_on or set()

    def publish(self, channel: str, payload: dict[str, Any]) -> None:
        if channel in self.fail_on:
            raise RuntimeError("appsync publish unavailable")
        self.published.append((channel, payload))

    @property
    def channels(self) -> list[str]:
        return [channel for channel, _ in self.published]


# --------------------------------------------------------------------------
# Filter + channel naming
# --------------------------------------------------------------------------


def test_filter_includes_new_types_recall_state_event_and_delivered_events() -> None:
    """The bridge filter: the three new types + the recall/bypass delivered
    state event + the delivered project-management event types."""
    assert {
        "CustomerProjectAssignmentChangeEvent",
        "ProjectTaskAssignmentChangeEvent",
        "ProjectChecklistStateChangeEvent",
    } <= ROUTED_EVENT_TYPES
    assert "ProjectTaskStateChangeEvent" in ROUTED_EVENT_TYPES
    assert {
        "CustomerProjectCreateEvent",
        "CustomerProjectStateChangeEvent",
        "MilestoneStateChangeEvent",
        "RaItemStateChangeEvent",
        "AppointmentCreateEvent",
        "AppointmentStateChangeEvent",
        "DocumentCreateEvent",
        "DocumentVersionCreateEvent",
        "NoteCreateEvent",
        "NoteDeleteEvent",
    } <= ROUTED_EVENT_TYPES
    assert len(ROUTED_EVENT_TYPES) == 14


def test_channel_templates_are_the_two_pinned_families() -> None:
    assert PROJECT_CHANNEL_TEMPLATE == "/projects/{projectId}"
    assert FOLLOWUPS_CHANNEL_TEMPLATE == "/users/{userId}/followups"


def test_followups_channel_only_covers_assignment_and_task_assignment_events() -> None:
    """Follow-ups channel = assignment and task events where the user is the
    new or previous owner only — no checklist-item routing."""
    assert FOLLOWUPS_OWNER_EVENT_TYPES == {
        "CustomerProjectAssignmentChangeEvent",
        "ProjectTaskAssignmentChangeEvent",
    }
    assert "ProjectChecklistStateChangeEvent" not in FOLLOWUPS_OWNER_EVENT_TYPES


# --------------------------------------------------------------------------
# Routing — assignment event
# --------------------------------------------------------------------------


def test_assignment_event_routes_to_project_and_both_owners_followups() -> None:
    detail = envelope(
        "CustomerProjectAssignmentChangeEvent",
        subject="proj-1",
        event={
            "customerProjectId": "proj-1",
            "customerExternalId": "ext-cust-9",
            "assignment": {
                "previousOwnerUserId": "pm-1",
                "ownerUserId": "pm-2",
                "mode": "transfer",
                "actorUserId": "pm-9",  # actor is neither owner — must NOT get a channel
                "assignedAt": "2026-12-26T10:00:00Z",
            },
        },
    )
    assert channels_for_event(detail) == [
        "/projects/proj-1",
        "/users/pm-1/followups",
        "/users/pm-2/followups",
    ]


def test_assignment_event_from_the_queue_routes_to_the_new_owner_only() -> None:
    """Claim from the unassigned queue: previousOwnerUserId is null."""
    detail = envelope(
        "CustomerProjectAssignmentChangeEvent",
        subject="proj-2",
        event={
            "customerProjectId": "proj-2",
            "assignment": {
                "previousOwnerUserId": None,
                "ownerUserId": "pm-2",
                "mode": "claim",
                "actorUserId": "pm-2",
                "assignedAt": "2026-12-26T10:00:00Z",
            },
        },
    )
    assert channels_for_event(detail) == [
        "/projects/proj-2",
        "/users/pm-2/followups",
    ]


def test_assignment_event_deduplicates_when_owner_is_previous_owner() -> None:
    detail = envelope(
        "CustomerProjectAssignmentChangeEvent",
        subject="proj-3",
        event={
            "customerProjectId": "proj-3",
            "assignment": {
                "previousOwnerUserId": "pm-1",
                "ownerUserId": "pm-1",
                "mode": "assign",
                "actorUserId": "pgm-1",
                "assignedAt": "2026-12-26T10:00:00Z",
            },
        },
    )
    assert channels_for_event(detail) == [
        "/projects/proj-3",
        "/users/pm-1/followups",
    ]


# --------------------------------------------------------------------------
# Routing — task assignment event
# --------------------------------------------------------------------------


def test_task_assignment_event_routes_project_and_both_owners() -> None:
    detail = envelope(
        "ProjectTaskAssignmentChangeEvent",
        subject="t-1",
        event={
            "projectTaskId": "t-1",
            "customerProjectId": "proj-1",
            "action": "transferred",
            "previousOwnerUserId": "pm-1",
            "ownerUserId": "pm-2",
            "actorUserId": "pgm-1",
            "changedAt": "2026-12-26T10:00:00Z",
        },
    )
    assert channels_for_event(detail) == [
        "/projects/proj-1",
        "/users/pm-1/followups",
        "/users/pm-2/followups",
    ]


def test_task_recall_assignment_event_routes_previous_owner_only() -> None:
    detail = envelope(
        "ProjectTaskAssignmentChangeEvent",
        subject="t-2",
        event={
            "projectTaskId": "t-2",
            "customerProjectId": "proj-1",
            "action": "recalled",
            "previousOwnerUserId": "pm-1",
            "ownerUserId": None,
            "status": "open",
            "actorUserId": "pm-1",
            "changedAt": "2026-12-26T10:00:00Z",
        },
    )
    assert channels_for_event(detail) == [
        "/projects/proj-1",
        "/users/pm-1/followups",
    ]


# --------------------------------------------------------------------------
# Routing — checklist event (project channel ONLY)
# --------------------------------------------------------------------------


def test_checklist_event_routes_to_project_channel_only() -> None:
    detail = envelope(
        "ProjectChecklistStateChangeEvent",
        subject="checklist-1",
        event={
            "projectChecklistId": "checklist-1",
            "customerProjectId": "proj-1",
            "kind": "handoff",
            "projectChecklistItemId": "item-1",
            "state": "complete",
            "completedByUserId": "pm-1",
            "completedAt": "2026-12-26T10:00:00Z",
        },
    )
    assert channels_for_event(detail) == ["/projects/proj-1"]


# --------------------------------------------------------------------------
# Routing — delivered ProjectTaskStateChangeEvent (recall/bypass)
# --------------------------------------------------------------------------


def test_task_state_event_routes_to_project_when_payload_or_hint_has_the_project() -> (
    None
):
    """Contract 1.3.0's ProjectTaskStateChangeEvent carries only the task id
    and status; the bridge routes it to the project channel when a project id
    is available (payload enrichment or the paired assignment event in the
    same batch). It never routes follow-ups (owner fields are absent)."""
    state = envelope(
        "ProjectTaskStateChangeEvent",
        subject="t-1",
        event={"projectTask": {"id": "t-1", "status": "bypassed"}},
    )
    assert channels_for_event(state) == []
    assert channels_for_event(state, project_id_hint="proj-1") == ["/projects/proj-1"]
    enriched = envelope(
        "ProjectTaskStateChangeEvent",
        subject="t-1",
        event={
            "customerProjectId": "proj-2",
            "projectTask": {"id": "t-1", "status": "open"},
        },
    )
    assert channels_for_event(enriched) == ["/projects/proj-2"]


def test_recall_pair_in_one_batch_routes_the_state_event_to_the_project_channel() -> (
    None
):
    """Recall publishes the assignment event and the delivered state event in
    one transaction; whichever arrives first, the batch hint lets the state
    event reach the project channel. The duplicate invalidation is harmless."""
    assignment = envelope(
        "ProjectTaskAssignmentChangeEvent",
        subject="t-1",
        event={
            "projectTaskId": "t-1",
            "customerProjectId": "proj-1",
            "action": "recalled",
            "previousOwnerUserId": "pm-1",
            "ownerUserId": None,
            "status": "open",
            "actorUserId": "pm-1",
            "changedAt": "2026-12-26T10:00:00Z",
        },
    )
    state = envelope(
        "ProjectTaskStateChangeEvent",
        subject="t-1",
        event={"projectTask": {"id": "t-1", "status": "open"}},
    )
    records = [sqs_record("m-state", state), sqs_record("m-assignment", assignment)]
    fake = FakePublisher()
    result = process_records(records, publisher=fake)
    assert result == {"batchItemFailures": []}
    assert fake.channels == [
        "/projects/proj-1",  # state event (hint), then assignment
        "/projects/proj-1",
        "/users/pm-1/followups",
    ]


# --------------------------------------------------------------------------
# Routing — delivered project-management events
# --------------------------------------------------------------------------


def test_delivered_project_events_route_to_the_project_channel() -> None:
    create = envelope(
        "CustomerProjectCreateEvent",
        subject="proj-1",
        event={"customerProject": {"id": "proj-1", "name": "Acme rollout"}},
    )
    state = envelope(
        "CustomerProjectStateChangeEvent",
        subject="proj-1",
        event={"customerProject": {"id": "proj-1", "state": "closed"}},
    )
    document = envelope(
        "DocumentCreateEvent",
        subject="doc-1",
        event={
            "document": {
                "id": "doc-1",
                "customerProjectId": "proj-1",
                "documentType": "sow",
                "version": 1,
            }
        },
    )
    document_version = envelope(
        "DocumentVersionCreateEvent",
        subject="doc-1",
        event={
            "document": {
                "id": "doc-1",
                "version": 2,
                "documentType": "sow",
                "customerProjectId": "proj-1",
            }
        },
    )
    note = envelope(
        "NoteCreateEvent",
        subject="note-1",
        event={
            "note": {"id": "note-1", "customerProjectId": "proj-1", "text": "hello"}
        },
    )
    appointment = envelope(
        "AppointmentCreateEvent",
        subject="appt-1",
        event={
            "appointment": {
                "id": "appt-1",
                "customerProjectId": "proj-1",
                "status": "initialized",
            }
        },
    )
    for detail in (create, state, document, document_version, note, appointment):
        assert channels_for_event(detail) == ["/projects/proj-1"]


def test_events_without_routable_targets_are_skipped() -> None:
    """Delivered payloads that carry no project id (NoteDeleteEvent, milestone
    or RAID-item state changes, appointment state changes) cannot be routed to
    a specific project channel; the bridge acknowledges them without a publish
    (the <=30 s fallback poll covers liveness)."""
    note_delete = envelope(
        "NoteDeleteEvent", subject="note-1", event={"note": {"id": "note-1"}}
    )
    milestone = envelope(
        "MilestoneStateChangeEvent",
        subject="ms-1",
        event={"milestone": {"id": "ms-1", "state": "achieved"}},
    )
    ra_item = envelope(
        "RaItemStateChangeEvent",
        subject="ra-1",
        event={"raItem": {"id": "ra-1", "status": "closed"}},
    )
    appointment_state = envelope(
        "AppointmentStateChangeEvent",
        subject="appt-1",
        event={"appointment": {"id": "appt-1", "status": "confirmed"}},
    )
    for detail in (note_delete, milestone, ra_item, appointment_state):
        assert channels_for_event(detail) == []


def test_unknown_event_type_and_other_component_events_route_nowhere() -> None:
    unknown = envelope(
        "SomethingNewEvent", subject="x-1", event={"customerProjectId": "proj-1"}
    )
    other = envelope(
        "CustomerProjectAssignmentChangeEvent",
        subject="proj-1",
        source="urn:galaxy:product-ordering",
        event={"customerProjectId": "proj-1"},
    )
    assert channels_for_event(unknown) == []
    assert channels_for_event(other) == []


def test_payload_for_event_is_the_appsync_live_event_shape() -> None:
    detail = envelope(
        "CustomerProjectAssignmentChangeEvent",
        subject="proj-1",
        event={"customerProjectId": "proj-1", "assignment": {"ownerUserId": "pm-2"}},
    )
    payload = payload_for_event(detail)
    assert payload == {
        "type": "galaxy.project-management.CustomerProjectAssignmentChangeEvent",
        "subject": "proj-1",
        "data": {"customerProjectId": "proj-1", "assignment": {"ownerUserId": "pm-2"}},
    }


# --------------------------------------------------------------------------
# Batch processing
# --------------------------------------------------------------------------


def test_process_records_publishes_assignment_and_checklist_events_acks_the_rest() -> (
    None
):
    assignment = envelope(
        "CustomerProjectAssignmentChangeEvent",
        subject="proj-1",
        event={
            "customerProjectId": "proj-1",
            "assignment": {
                "previousOwnerUserId": "pm-1",
                "ownerUserId": "pm-2",
                "mode": "transfer",
                "actorUserId": "pgm-1",
                "assignedAt": "2026-12-26T10:00:00Z",
            },
        },
    )
    checklist = envelope(
        "ProjectChecklistStateChangeEvent",
        subject="checklist-1",
        event={
            "projectChecklistId": "checklist-1",
            "customerProjectId": "proj-1",
            "kind": "closure",
            "projectChecklistItemId": "item-1",
            "state": "complete",
            "completedByUserId": "pm-1",
            "completedAt": "2026-12-26T10:00:00Z",
        },
    )
    records = [
        sqs_record("m-1", assignment),
        sqs_record("m-2", checklist),
        sqs_record("m-3", None, raw_body="{not json"),
        sqs_record("m-4", envelope("SomethingNewEvent", subject="x", event={})),
        sqs_record(
            "m-5",
            envelope(
                "CustomerProjectAssignmentChangeEvent",
                subject="proj-9",
                source="urn:galaxy:product-ordering",
                event={"customerProjectId": "proj-9"},
            ),
        ),
    ]
    fake = FakePublisher()
    result = process_records(records, publisher=fake)
    assert result == {"batchItemFailures": []}
    assert fake.channels == [
        "/projects/proj-1",
        "/users/pm-1/followups",
        "/users/pm-2/followups",
        "/projects/proj-1",  # checklist: project channel only
    ]
    published_payloads = [payload for _, payload in fake.published]
    assert (
        published_payloads[0]["type"]
        == "galaxy.project-management.CustomerProjectAssignmentChangeEvent"
    )
    assert published_payloads[3] == {
        "type": "galaxy.project-management.ProjectChecklistStateChangeEvent",
        "subject": "checklist-1",
        "data": checklist["data"]["event"],
    }


def test_process_records_reports_only_the_failed_record_for_redelivery() -> None:
    assignment = envelope(
        "CustomerProjectAssignmentChangeEvent",
        subject="proj-1",
        event={
            "customerProjectId": "proj-1",
            "assignment": {
                "previousOwnerUserId": "pm-1",
                "ownerUserId": "pm-2",
                "mode": "transfer",
                "actorUserId": "pgm-1",
                "assignedAt": "2026-12-26T10:00:00Z",
            },
        },
    )
    checklist = envelope(
        "ProjectChecklistStateChangeEvent",
        subject="checklist-1",
        event={"customerProjectId": "proj-1", "projectChecklistItemId": "item-1"},
    )
    records = [sqs_record("m-ok", assignment), sqs_record("m-fail", checklist)]
    # The assignment also publishes to /projects/proj-1 → make it succeed by
    # failing only after the first publish call instead.
    calls: list[tuple[str, dict[str, Any]]] = []

    class FailSecondPublisher:
        def publish(self, channel: str, payload: dict[str, Any]) -> None:
            calls.append((channel, payload))
            if len(calls) == 4:  # 3 assignment channels + the checklist channel
                raise RuntimeError("appsync publish unavailable")

    result = process_records(records, publisher=FailSecondPublisher())
    assert result == {"batchItemFailures": [{"itemIdentifier": "m-fail"}]}
    assert [channel for channel, _ in calls] == [
        "/projects/proj-1",
        "/users/pm-1/followups",
        "/users/pm-2/followups",
        "/projects/proj-1",
    ]


def test_lambda_handler_builds_the_publisher_and_returns_batch_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assignment = envelope(
        "CustomerProjectAssignmentChangeEvent",
        subject="proj-1",
        event={
            "customerProjectId": "proj-1",
            "assignment": {
                "previousOwnerUserId": None,
                "ownerUserId": "pm-2",
                "mode": "claim",
                "actorUserId": "pm-2",
                "assignedAt": "2026-12-26T10:00:00Z",
            },
        },
    )
    fake = FakePublisher()
    monkeypatch.setattr(handler_mod, "build_publisher", lambda: fake)
    result = lambda_handler({"Records": [sqs_record("m-1", assignment)]}, None)
    assert result == {"batchItemFailures": []}
    assert fake.channels == ["/projects/proj-1", "/users/pm-2/followups"]


# --------------------------------------------------------------------------
# AppSync Events publisher (HTTP publish + secret handling)
# --------------------------------------------------------------------------


class HttpRecorder:
    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.calls: list[tuple[str, bytes, dict[str, str]]] = []

    def __call__(
        self, url: str, body: bytes, headers: dict[str, str]
    ) -> tuple[int, bytes]:
        self.calls.append((url, body, headers))
        return self.status, b"{}"


def test_publisher_reads_secret_once_and_posts_the_appsync_http_payload() -> None:
    secret_reads: list[str] = []

    def read_secret(name: str) -> str:
        secret_reads.append(name)
        return API_KEY_VALUE

    http = HttpRecorder()
    publisher = AppSyncEventsPublisher(
        endpoint=ENDPOINT,
        api_key_secret_name=SECRET_NAME,
        secret_reader=read_secret,
        http_post=http,
    )
    payload = {
        "type": "galaxy.project-management.CustomerProjectAssignmentChangeEvent",
        "subject": "proj-1",
        "data": {"customerProjectId": "proj-1"},
    }
    publisher.publish("/projects/proj-1", payload)
    publisher.publish("/users/pm-1/followups", payload)
    assert secret_reads == [SECRET_NAME]
    assert len(http.calls) == 2
    url, body, headers = http.calls[0]
    assert url == ENDPOINT
    assert headers["Content-Type"] == "application/json"
    assert headers["x-api-key"] == API_KEY_VALUE
    body_json = json.loads(body.decode("utf-8"))
    assert body_json["channel"] == "/projects/proj-1"
    assert len(body_json["events"]) == 1
    assert isinstance(body_json["events"][0], str)
    assert json.loads(body_json["events"][0]) == payload


def test_publisher_failure_raises_status_only_no_secret(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def read_secret(name: str) -> str:
        return API_KEY_VALUE

    http = HttpRecorder(status=403)
    publisher = AppSyncEventsPublisher(
        endpoint=ENDPOINT,
        api_key_secret_name=SECRET_NAME,
        secret_reader=read_secret,
        http_post=http,
    )
    with caplog.at_level("DEBUG"), pytest.raises(RuntimeError) as exc_info:
        publisher.publish("/projects/proj-1", {"type": "x"})
    assert "403" in str(exc_info.value)
    assert API_KEY_VALUE not in str(exc_info.value)
    assert API_KEY_VALUE not in caplog.text


def test_build_publisher_resolves_the_stack_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GALAXY_APPSYNC_EVENTS_ENDPOINT", ENDPOINT)
    monkeypatch.setenv("GALAXY_APPSYNC_EVENTS_API_KEY_SECRET", SECRET_NAME)
    publisher = build_publisher()
    assert isinstance(publisher, AppSyncEventsPublisher)
    # Either env key missing → fail fast (a deployment defect, not a silent no-op).
    monkeypatch.delenv("GALAXY_APPSYNC_EVENTS_API_KEY_SECRET")
    with pytest.raises(RuntimeError):
        build_publisher()
