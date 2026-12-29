"""Bridge routing + liveness tests for the Portal AppSync Events bridge
(add-pm-assignment-and-checklists, task 12.5; design › Integration › AppSync
Events bridge; design › Test design hooks › Bridge routing and bypass
residual; threat-model TM-1; build note O-1; m-3409 accepted residual).

The real SQS consumer handler
(``infra/lambda/portal-events-bridge/src/.../handler.py``) runs with a fake
publisher and asserts by channel and payload:

* a recall's paired ``ProjectTaskAssignmentChangeEvent`` +
  ``ProjectTaskStateChangeEvent`` in ONE batch route the assignment event to
  ``/projects/{projectId}`` and both owners' ``/users/{userId}/followups`` and
  the state event to ``/projects/{projectId}`` via the same-batch hint
  (record order independent);
* a standalone bypass state event is acknowledged with no publish — the
  m-3409 accepted residual (liveness rides the ≤30 s fallback poll, never an
  event-only claim);
* a recall whose two events land in DIFFERENT batches still routes the
  assignment event and its invalidations (the state-only batch is acked);
* checklist events route to ``/projects/{projectId}`` only (never follow-ups);
* project-assignment events route to both the new and previous owner's
  follow-up channel only;
* an unknown / other-component / malformed record is permanently acked; a
  publish failure reports only the failing record in ``batchItemFailures``
  for SQS redelivery;
* the fallback poll is 30000 ms (``FALLBACK_POLL_MS``) and the queue view
  makes no event-only-liveness claim.

Run (from the repository root)::

    uv run pytest tests/integration/test_pm_assignment_bridge_routing.py -q
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "infra" / "lambda" / "portal-events-bridge" / "src"))

from galaxy_portal_events_bridge.handler import (
    FOLLOWUPS_CHANNEL_TEMPLATE,
    PROJECT_CHANNEL_TEMPLATE,
    process_records,
)

PROJECT_ID = "b1c2d3e4-0000-4000-8000-000000000001"
TASK_ID = "f5a6b7c8-0000-4000-8000-000000000001"
CHECKLIST_ID = "c9d0e1f2-0000-4000-8000-000000000001"
ITEM_ID = "a2b3c4d5-0000-4000-8000-000000000001"


def envelope(event_type: str, *, subject: str, event: dict[str, Any]) -> dict[str, Any]:
    """A CloudEvents 1.0 project-management envelope (the hub delivers the
    ``detail`` unchanged)."""
    event_id = "11111111-1111-4111-8111-111111111111"
    return {
        "specversion": "1.0",
        "id": event_id,
        "source": "urn:galaxy:project-management",
        "type": f"galaxy.project-management.{event_type}",
        "subject": subject,
        "datacontenttype": "application/json",
        "correlationid": "corr-bridge-1",
        "data": {
            "eventId": event_id,
            "eventTime": "2026-12-26T10:00:00Z",
            "eventType": event_type,
            "correlationId": "corr-bridge-1",
            "event": event,
        },
    }


def sqs_record(message_id: str, detail: dict[str, Any] | None) -> dict[str, Any]:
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
    """Records every publish; optionally raises for a given channel."""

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


# --- Recall pair in one batch -------------------------------------------------


def _recall_details() -> tuple[dict[str, Any], dict[str, Any]]:
    assignment = envelope(
        "ProjectTaskAssignmentChangeEvent",
        subject=TASK_ID,
        event={
            "projectTaskId": TASK_ID,
            "customerProjectId": PROJECT_ID,
            "action": "recalled",
            "previousOwnerUserId": "pm-1",
            "ownerUserId": None,
            "status": "open",
            "actorUserId": "pm-1",
            "changedAt": "2026-12-26T09:30:00Z",
        },
    )
    state = envelope(
        "ProjectTaskStateChangeEvent",
        subject=TASK_ID,
        event={"projectTask": {"id": TASK_ID, "status": "open"}},
    )
    return assignment, state


def test_recall_pair_in_one_batch_routes_assignment_and_state_to_project_and_owners() -> (
    None
):
    """A recall's two events in one batch: the assignment event routes to the
    project channel and both owners' follow-up channels (the previous owner
    pm-1 only — the null new owner is skipped); the state event routes to the
    project channel via the same-batch hint regardless of record order."""
    assignment, state = _recall_details()
    published = FakePublisher()
    # State event FIRST in the batch: the hint must still find its project.
    result = process_records(
        [
            sqs_record("m-state", state),
            sqs_record("m-assignment", assignment),
        ],
        publisher=published,
    )
    assert result == {"batchItemFailures": []}

    expected_project = PROJECT_CHANNEL_TEMPLATE.format(projectId=PROJECT_ID)
    expected_owner = FOLLOWUPS_CHANNEL_TEMPLATE.format(userId="pm-1")
    assert published.channels.count(expected_project) == 2, published.channels
    assert published.channels.count(expected_owner) == 1
    assert set(published.channels) == {expected_project, expected_owner}

    # The state event's payload names the task as open; the assignment payload
    # carries owner null/status open/action recalled.
    state_published = next(
        payload
        for channel, payload in published.published
        if channel == expected_project
        and payload["type"].endswith("ProjectTaskStateChangeEvent")
    )
    assert state_published["data"]["projectTask"] == {"id": TASK_ID, "status": "open"}
    assignment_published = next(
        payload
        for channel, payload in published.published
        if payload["type"].endswith("ProjectTaskAssignmentChangeEvent")
    )
    assert assignment_published["data"]["ownerUserId"] is None
    assert assignment_published["data"]["status"] == "open"
    assert assignment_published["data"]["action"] == "recalled"


# --- Standalone bypass state event: acked without publish (m-3409) ------------


def test_standalone_bypass_state_event_is_acked_without_publish_m3409() -> None:
    """m-3409 accepted residual: the delivered ``ProjectTaskStateChangeEvent``
    body carries only the task id + status (no projectId/owner), so a
    standalone bypass state event has no routable target — it is acknowledged
    with NO publish and NO failure; liveness for bypass rides the ≤30 s
    fallback poll (O-1), never an event-only claim."""
    bypass = envelope(
        "ProjectTaskStateChangeEvent",
        subject=TASK_ID,
        event={"projectTask": {"id": TASK_ID, "status": "bypassed"}},
    )
    published = FakePublisher()
    result = process_records([sqs_record("m-bypass", bypass)], publisher=published)
    assert result == {"batchItemFailures": []}
    assert published.published == [], "a standalone bypass is acked, never published"


# --- Recall events in different batches ---------------------------------------


def test_recall_events_in_different_batches_still_route_assignment_and_invalidation() -> (
    None
):
    """A recall whose two events land in different SQS batches: the
    state-only batch is acked (no publish, no failure) and the assignment
    batch still routes the project channel + the previous owner's follow-ups —
    the assignment event is the routing carrier (m-3409)."""
    assignment, state = _recall_details()
    published = FakePublisher()

    state_only = process_records([sqs_record("m-state", state)], publisher=published)
    assert state_only == {"batchItemFailures": []}
    assert published.published == []

    assignment_only = process_records(
        [sqs_record("m-assignment", assignment)], publisher=published
    )
    assert assignment_only == {"batchItemFailures": []}
    assert set(published.channels) == {
        PROJECT_CHANNEL_TEMPLATE.format(projectId=PROJECT_ID),
        FOLLOWUPS_CHANNEL_TEMPLATE.format(userId="pm-1"),
    }


# --- Checklist events: project only, never follow-ups -------------------------


def test_checklist_state_event_routes_project_channel_only() -> None:
    """A checklist completion routes to ``/projects/{projectId}`` only — the
    follow-ups channel never receives checklist events (D-FOLLOWUPS-CHECKLISTS)."""
    checklist = envelope(
        "ProjectChecklistStateChangeEvent",
        subject=CHECKLIST_ID,
        event={
            "projectChecklistId": CHECKLIST_ID,
            "customerProjectId": PROJECT_ID,
            "kind": "handoff",
            "projectChecklistItemId": ITEM_ID,
            "state": "complete",
            "completedByUserId": "pm-1",
            "completedAt": "2026-12-26T10:00:00Z",
        },
    )
    published = FakePublisher()
    result = process_records(
        [sqs_record("m-checklist", checklist)], publisher=published
    )
    assert result == {"batchItemFailures": []}
    assert published.channels == [PROJECT_CHANNEL_TEMPLATE.format(projectId=PROJECT_ID)]
    assert not any(channel.startswith("/users/") for channel in published.channels)


# --- Project assignment: new and previous owner follow-ups -------------------


def test_project_assignment_event_routes_project_and_both_owner_followups() -> None:
    """A project-assignment event routes to the project channel and to both
    the new and previous owner's follow-up channel; the actor who is neither
    owner receives nothing."""
    assignment = envelope(
        "CustomerProjectAssignmentChangeEvent",
        subject=PROJECT_ID,
        event={
            "customerProjectId": PROJECT_ID,
            "customerExternalId": "c-1",
            "assignment": {
                "previousOwnerUserId": "pm-1",
                "ownerUserId": "pm-2",
                "mode": "transfer",
                "actorUserId": "pm-admin",
                "assignedAt": "2026-12-26T10:00:00Z",
            },
        },
    )
    published = FakePublisher()
    result = process_records([sqs_record("m-assign", assignment)], publisher=published)
    assert result == {"batchItemFailures": []}
    assert set(published.channels) == {
        PROJECT_CHANNEL_TEMPLATE.format(projectId=PROJECT_ID),
        FOLLOWUPS_CHANNEL_TEMPLATE.format(userId="pm-1"),
        FOLLOWUPS_CHANNEL_TEMPLATE.format(userId="pm-2"),
    }
    assert (
        FOLLOWUPS_CHANNEL_TEMPLATE.format(userId="pm-admin") not in published.channels
    )


# --- Rejection + publish failure recovery ------------------------------------


def test_unknown_other_component_and_malformed_records_are_acked_no_publish() -> None:
    """Another component's event, an unknown PM event type and a malformed
    record (no detail) are permanently acked: no publish, no failure."""
    other = envelope(
        "ProductOrderCreateEvent",
        subject="po-1",
        event={"id": "po-1"},
    )
    other["source"] = "urn:galaxy:product-ordering"
    other["type"] = "galaxy.product-ordering.ProductOrderCreateEvent"
    unknown = envelope("SomeFutureProjectEvent", subject=PROJECT_ID, event={})
    malformed = sqs_record("m-bad", None)
    malformed["body"] = "not-json"
    published = FakePublisher()
    result = process_records(
        [
            sqs_record("m-other", other),
            sqs_record("m-unknown", unknown),
            malformed,
        ],
        publisher=published,
    )
    assert result == {"batchItemFailures": []}
    assert published.published == []


def test_publish_failure_reports_only_the_failing_record_and_redelivery_publishes() -> (
    None
):
    """A transient publish failure reports only that record in
    ``batchItemFailures`` (SQS redelivery, DLQ after 5), the other record is
    published, and the redelivered batch succeeds."""

    def state_event(task_id: str, status: str) -> dict[str, Any]:
        return envelope(
            "ProjectTaskAssignmentChangeEvent",
            subject=task_id,
            event={
                "projectTaskId": task_id,
                "customerProjectId": PROJECT_ID,
                "action": "transferred",
                "previousOwnerUserId": "pm-1",
                "ownerUserId": "pm-2",
                "actorUserId": "pm-1",
                "changedAt": "2026-12-26T10:00:00Z",
            },
        )

    failing_event = state_event("t-fail", "open")
    failing_event["data"]["event"]["ownerUserId"] = "pm-2"
    healthy_event = state_event("t-good", "open")
    healthy_event["data"]["event"]["ownerUserId"] = "pm-3"
    failing_channel = FOLLOWUPS_CHANNEL_TEMPLATE.format(userId="pm-2")
    published = FakePublisher(fail_on={failing_channel})
    result = process_records(
        [
            sqs_record("m-fail", failing_event),
            sqs_record("m-good", healthy_event),
        ],
        publisher=published,
    )
    assert result["batchItemFailures"] == [{"itemIdentifier": "m-fail"}]
    # The failing record published the project channel before failing on the
    # follow-ups channel; the healthy record published all its channels.
    assert PROJECT_CHANNEL_TEMPLATE.format(projectId=PROJECT_ID) in published.channels
    assert FOLLOWUPS_CHANNEL_TEMPLATE.format(userId="pm-3") in published.channels

    # Redelivery with a healthy publisher succeeds (partial-batch semantics).
    healthy = FakePublisher()
    retry = process_records([sqs_record("m-fail", failing_event)], publisher=healthy)
    assert retry == {"batchItemFailures": []}
    assert set(healthy.channels) == {
        PROJECT_CHANNEL_TEMPLATE.format(projectId=PROJECT_ID),
        FOLLOWUPS_CHANNEL_TEMPLATE.format(userId="pm-1"),
        FOLLOWUPS_CHANNEL_TEMPLATE.format(userId="pm-2"),
    }


# --- Fallback poll (O-1 liveness) --------------------------------------------


def test_fallback_poll_interval_is_30000ms_and_queue_view_makes_no_event_only_claim() -> (
    None
):
    """O-1 / m-3409: the shared fallback poll is 30000 ms (never faster than
    30 s) and the queue view makes no event-only-liveness claim for the whole
    queue (third-party removals for non-covering viewers ride the poll)."""
    cache = (ROOT / "packages" / "ui-kit" / "src" / "live" / "cache.ts").read_text()
    match = re.search(r"FALLBACK_POLL_MS\s*=\s*([0-9_]+)", cache)
    assert match is not None, "FALLBACK_POLL_MS is defined in ui-kit live cache"
    value = int(match.group(1).replace("_", ""))
    assert value == 30_000
    assert value >= 30_000

    invalidation = (
        ROOT / "apps" / "project-portal" / "src" / "lib" / "events" / "invalidation.ts"
    ).read_text()
    assert "FALLBACK_POLL_MS" in invalidation
    queue_view = (
        ROOT / "apps" / "project-portal" / "src" / "routes" / "QueueView.tsx"
    ).read_text()
    assert "FALLBACK_POLL_MS" in queue_view
    assert (
        "no event-only-liveness" in queue_view.lower()
        or "NO event-only-liveness" in queue_view
    )
