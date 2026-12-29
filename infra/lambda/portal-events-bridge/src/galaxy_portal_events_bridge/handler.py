"""Portal events bridge — project-management events → AppSync Events
(add-pm-assignment-and-checklists task 11.4; design › UI › Live updates;
design › Integration › AppSync Events bridge; threat-model TM-1/B4; former
task 7.2).

The Lambda consumes the hub-registered ``component=project-management``
delivery queue (SQS batch 10, ``ReportBatchItemFailures``) and publishes each
supported project-management event to the AppSync Events channels:

- ``/projects/{projectId}`` — delivered project-management events + the three
  new PM-workspace event types (assignment, task assignment, checklist state)
  + the delivered ``ProjectTaskStateChangeEvent`` emitted by recall/bypass.
- ``/users/{userId}/followups`` — assignment and task-assignment events where
  the user is the **new or previous owner only** (the follow-ups view is owned
  projects + assigned tasks; checklist events never route to follow-ups).

**Message contract:** each SQS record's body is the EventBridge event JSON
whose ``detail`` is the CloudEvents 1.0 envelope delivered unchanged by the
hub (``contracts/asyncapi/project-management.yaml`` 1.3.0; envelope per
``event-hub.yaml``). The bridge publishes a lightweight ``{type, subject,
data}`` payload per channel where ``data`` is ``detail.data.event``.

**Publish credential (TM-1):** the shared AppSync Events API key is
publish-side only. It lives in Secrets Manager
(``GALAXY_APPSYNC_EVENTS_API_KEY_SECRET``, secret
``galaxy/dev/appsync/events-api-key``), is read at runtime by this Lambda
ONLY, is cached in memory for the invocation, and is never logged, returned
or embedded in any client bundle or browser-accepted configuration. Browser
subscriptions use the AppSync Events Lambda authorizer (task 11.5).

**Failure semantics:** a malformed record, another component's event, an
unknown event type or an event with no routable target is permanently acked
(logged, no retry). A publish failure is transient — the record is reported
in ``batchItemFailures`` for SQS redelivery (DLQ after 5 attempts); the hub
outbox announcement stays the durable contract.

**AppSync Events HTTP publish (verified against the current AWS docs —
"Publish events via HTTP"):** POST to the API's HTTP endpoint with
``x-api-key`` and the body ``{"channel": "<channel>", "events": ["<stringified
JSON payload>"]}`` (up to 5 events per request; one per publish here).
"""

from __future__ import annotations

import json
import logging
import os
import urllib.request
from collections.abc import Callable, Sequence
from typing import Any

__all__ = [
    "FOLLOWUPS_CHANNEL_TEMPLATE",
    "FOLLOWUPS_OWNER_EVENT_TYPES",
    "PROJECT_CHANNEL_TEMPLATE",
    "PROJECT_MANAGEMENT_PREFIX",
    "ROUTED_EVENT_TYPES",
    "AppSyncEventsPublisher",
    "PermanentRejectError",
    "build_publisher",
    "channels_for_event",
    "lambda_handler",
    "owner_user_ids_for",
    "payload_for_event",
    "process_records",
    "project_id_for",
]

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

#: The publishing component (source + CloudEvents type prefix).
PROJECT_MANAGEMENT_COMPONENT = "project-management"
PROJECT_MANAGEMENT_SOURCE = "urn:galaxy:project-management"
PROJECT_MANAGEMENT_PREFIX = "galaxy.project-management."

#: The two channel families (design › UI › Live updates — channel naming
#: pinned). The AppSync Events channel namespace is the first path segment
#: (`projects`, `users`); these are the full channel patterns.
PROJECT_CHANNEL_TEMPLATE = "/projects/{projectId}"
FOLLOWUPS_CHANNEL_TEMPLATE = "/users/{userId}/followups"

#: The event-type filter: the delivered project-management event types PLUS
#: the three new PM-workspace event types. The delivered
#: ProjectTaskStateChangeEvent is included for the recall/bypass emissions.
ROUTED_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "CustomerProjectCreateEvent",
        "CustomerProjectStateChangeEvent",
        "MilestoneStateChangeEvent",
        "RaItemStateChangeEvent",
        "ProjectTaskStateChangeEvent",
        "AppointmentCreateEvent",
        "AppointmentStateChangeEvent",
        "DocumentCreateEvent",
        "DocumentVersionCreateEvent",
        "NoteCreateEvent",
        "NoteDeleteEvent",
        "CustomerProjectAssignmentChangeEvent",
        "ProjectTaskAssignmentChangeEvent",
        "ProjectChecklistStateChangeEvent",
    }
)

#: Follow-ups channel routing: assignment and task-assignment events where
#: the user is the new or previous owner only — no checklist-item routing.
FOLLOWUPS_OWNER_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "CustomerProjectAssignmentChangeEvent",
        "ProjectTaskAssignmentChangeEvent",
    }
)

#: The project-assignment-change actions whose payload carries a project id.
_PROJECT_FALLBACK_EVENT_TYPES = frozenset(
    {"CustomerProjectCreateEvent", "CustomerProjectStateChangeEvent"}
)

#: Nested payload objects that carry a `customerProjectId` (or `id` for the
#: project resource itself) on delivered events.
_NESTED_PROJECT_ID_KEYS = (
    "customerProject",
    "document",
    "note",
    "appointment",
    "projectTask",
    "milestone",
    "raItem",
)

#: The AppSync Events publish timeout (seconds) per HTTP request.
_PUBLISH_TIMEOUT_SECONDS = 5.0


class PermanentRejectError(Exception):
    """A permanently rejected record (malformed/other-component) — ack, never
    retry."""


def _non_empty_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _event_type_of(detail: dict[str, Any]) -> str:
    """The bare project-management event-type name (e.g.
    ``CustomerProjectAssignmentChangeEvent``), or ``""`` when the type is not
    a project-management event."""
    raw = _non_empty_str(detail.get("type"))
    if raw is None:
        return ""
    if raw.startswith(PROJECT_MANAGEMENT_PREFIX):
        return raw[len(PROJECT_MANAGEMENT_PREFIX) :]
    # A short bare name is tolerated for internal callers; any other
    # component's ``galaxy.<component>.*`` type is not a PM event.
    if "." in raw:
        return ""
    return raw


def _is_project_management(detail: dict[str, Any]) -> bool:
    """Component check (defense-in-depth): a ``source`` that is present must
    be the project-management component source."""
    source = detail.get("source")
    return not (source is not None and source != PROJECT_MANAGEMENT_SOURCE)


def _event_body_of(detail: dict[str, Any]) -> dict[str, Any]:
    """``detail.data.event`` (the flat event body); empty dict when absent."""
    data = detail.get("data")
    if isinstance(data, dict):
        event = data.get("event")
        if isinstance(event, dict):
            return event
    event_alt = detail.get("event")
    if isinstance(event_alt, dict):
        return event_alt
    return {}


def project_id_for(
    event_type: str, event: dict[str, Any], subject: str | None = None
) -> str | None:
    """The project id for the ``/projects/{projectId}`` channel, if the
    payload carries it (design › UI › Live updates channel table)."""
    direct = _non_empty_str(event.get("customerProjectId"))
    if direct is not None:
        return direct
    for key in _NESTED_PROJECT_ID_KEYS:
        nested = event.get(key)
        if not isinstance(nested, dict):
            continue
        if key == "customerProject":
            candidate = _non_empty_str(nested.get("id"))
        else:
            candidate = _non_empty_str(
                nested.get("customerProjectId")
            ) or _non_empty_str(nested.get("projectId"))
        if candidate is not None:
            return candidate
    if event_type in _PROJECT_FALLBACK_EVENT_TYPES:
        return _non_empty_str(subject)
    return None


def owner_user_ids_for(event_type: str, event: dict[str, Any]) -> list[str]:
    """The follow-ups channel users: the new and previous owner only.

    Assignment and task-assignment events only — checklist events never route
    to follow-ups. ``None``/empty owners (e.g. a recall's new owner, a claim's
    previous owner) are skipped; duplicates are collapsed.
    """
    if event_type not in FOLLOWUPS_OWNER_EVENT_TYPES:
        return []
    candidates: list[Any]
    if event_type == "CustomerProjectAssignmentChangeEvent":
        assignment = event.get("assignment")
        if not isinstance(assignment, dict):
            return []
        candidates = [
            assignment.get("ownerUserId"),
            assignment.get("previousOwnerUserId"),
        ]
    else:  # ProjectTaskAssignmentChangeEvent
        candidates = [event.get("ownerUserId"), event.get("previousOwnerUserId")]
    return sorted({uid for uid in candidates if isinstance(uid, str) and uid})


def channels_for_event(
    detail: dict[str, Any], *, project_id_hint: str | None = None
) -> list[str]:
    """The AppSync Events channels one project-management envelope routes to.

    Returns ``[]`` for an unknown event type, another component's event, or an
    event whose payload carries no routable target (no project id / no owner
    fields — acknowledged without publishing; the <=30 s fallback poll covers
    liveness, build note O-1). The project channel comes first, then the
    follow-ups channels in sorted user-id order; duplicates are collapsed.
    """
    if not _is_project_management(detail):
        return []
    event_type = _event_type_of(detail)
    if event_type not in ROUTED_EVENT_TYPES:
        return []
    event = _event_body_of(detail)
    subject = _non_empty_str(detail.get("subject"))
    project_id = project_id_for(event_type, event, subject) or _non_empty_str(
        project_id_hint
    )
    channels: list[str] = []
    if project_id is not None:
        channels.append(PROJECT_CHANNEL_TEMPLATE.format(projectId=project_id))
    for user_id in owner_user_ids_for(event_type, event):
        channels.append(FOLLOWUPS_CHANNEL_TEMPLATE.format(userId=user_id))
    deduped: list[str] = []
    seen: set[str] = set()
    for channel in channels:
        if channel not in seen:
            seen.add(channel)
            deduped.append(channel)
    return deduped


def payload_for_event(detail: dict[str, Any]) -> dict[str, Any]:
    """The lightweight AppSync live payload: type, subject, data (the event
    body). Matches the portal's ``LiveEvent`` shape and cache-invalidation
    map (design › UI › Live updates)."""
    event_type = _event_type_of(detail)
    raw_type = _non_empty_str(detail.get("type"))
    if raw_type is None and event_type:
        raw_type = f"{PROJECT_MANAGEMENT_PREFIX}{event_type}"
    return {
        "type": raw_type,
        "subject": detail.get("subject"),
        "data": _event_body_of(detail),
    }


def _parse_record(record: dict[str, Any]) -> dict[str, Any]:
    """Parse one SQS record → the CloudEvents ``detail`` envelope."""
    body_raw = record.get("body")
    if not isinstance(body_raw, str) or not body_raw:
        raise PermanentRejectError("SQS record body is missing")
    try:
        body = json.loads(body_raw)
    except (ValueError, TypeError) as exc:
        raise PermanentRejectError("SQS record body is not JSON") from exc
    if not isinstance(body, dict):
        raise PermanentRejectError("SQS record body is not a JSON object")
    detail = body.get("detail")
    if not isinstance(detail, dict):
        raise PermanentRejectError("EventBridge detail is missing or not an object")
    return detail


def _task_id_of(detail: dict[str, Any]) -> str | None:
    event = _event_body_of(detail)
    task_id = _non_empty_str(event.get("projectTaskId"))
    if task_id is not None:
        return task_id
    project_task = event.get("projectTask")
    if isinstance(project_task, dict):
        nested = _non_empty_str(project_task.get("id"))
        if nested is not None:
            return nested
    return _non_empty_str(detail.get("subject"))


def _build_task_project_hints(details: Sequence[dict[str, Any]]) -> dict[str, str]:
    """Best-effort project-id hints from the batch's task-assignment events.

    A recall publishes a ``ProjectTaskAssignmentChangeEvent`` and a delivered
    ``ProjectTaskStateChangeEvent`` in the same transaction; the state event's
    contract body carries only the task id + status, so the paired assignment
    event's ``customerProjectId`` lets the state event reach
    ``/projects/{projectId}`` in the same batch regardless of record order.
    """
    hints: dict[str, str] = {}
    for detail in details:
        if not _is_project_management(detail):
            continue
        if _event_type_of(detail) != "ProjectTaskAssignmentChangeEvent":
            continue
        event = _event_body_of(detail)
        project_id = project_id_for("ProjectTaskAssignmentChangeEvent", event)
        task_id = _task_id_of(detail)
        if project_id is not None and task_id is not None:
            hints[task_id] = project_id
    return hints


def _http_post(url: str, body: bytes, headers: dict[str, str]) -> tuple[int, bytes]:
    """POST one AppSync Events publish request; return ``(status, body)``.

    HTTP error statuses are returned (not raised) so the publisher can map
    them to a status-only error — the request headers (which carry the API
    key) never appear in the error message or logs.
    """
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=_PUBLISH_TIMEOUT_SECONDS) as response:
        return int(getattr(response, "status", 200)), response.read()


def _read_secret(secret_name: str) -> str:
    """Read the publish-side AppSync Events API key from Secrets Manager at
    runtime (boto3 is provided by the Lambda Python runtime; lazy import keeps
    unit tests AWS-free)."""
    import boto3  # type: ignore[import-untyped]

    response = boto3.client("secretsmanager").get_secret_value(SecretId=secret_name)
    value = response.get("SecretString")
    if not isinstance(value, str) or not value:
        raise RuntimeError("AppSync events API key secret has no SecretString value")
    return value


class AppSyncEventsPublisher:
    """The AppSync Events HTTP publisher (API-key auth, publish-side only).

    The key is read from Secrets Manager once per instance (per Lambda
    invocation), held in memory only and never logged. The HTTP transport and
    secret reader are injectable for unit tests.
    """

    def __init__(
        self,
        *,
        endpoint: str,
        api_key_secret_name: str,
        secret_reader: Callable[[str], str] | None = None,
        http_post: Callable[[str, bytes, dict[str, str]], tuple[int, bytes]]
        | None = None,
    ) -> None:
        self._endpoint = endpoint.rstrip("/")
        self._secret_name = api_key_secret_name
        self._secret_reader = secret_reader or _read_secret
        self._http_post = http_post or _http_post
        self._api_key: str | None = None

    def _api_key_value(self) -> str:
        if self._api_key is None:
            self._api_key = self._secret_reader(self._secret_name)
        return self._api_key

    def publish(self, channel: str, payload: dict[str, Any]) -> None:
        """Publish one payload to one channel via the AppSync Events HTTP API.

        Body per the current AWS docs ("Publish events via HTTP"): POST to
        the API's HTTP endpoint (``.../event``) with ``x-api-key`` and
        ``{"channel": "<channel>", "events": ["<stringified JSON payload>"]}``.
        """
        api_key = self._api_key_value()
        body = json.dumps(
            {
                "channel": channel,
                "events": [json.dumps(payload, separators=(",", ":"))],
            }
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "x-api-key": api_key,
        }
        status, _ = self._http_post(self._endpoint, body, headers)
        if status < 200 or status >= 300:
            # Status only — never the API key or request headers.
            raise RuntimeError(f"AppSync Events publish failed (HTTP {status})")


def build_publisher() -> AppSyncEventsPublisher:
    """Build the publisher from the stack's env (fail fast — a missing env is
    a deployment defect, never a silent no-op)."""
    endpoint = os.environ.get("GALAXY_APPSYNC_EVENTS_ENDPOINT", "").strip()
    secret_name = os.environ.get("GALAXY_APPSYNC_EVENTS_API_KEY_SECRET", "").strip()
    if not endpoint or not secret_name:
        raise RuntimeError(
            "GALAXY_APPSYNC_EVENTS_ENDPOINT and GALAXY_APPSYNC_EVENTS_API_KEY_SECRET must be set"
        )
    return AppSyncEventsPublisher(endpoint=endpoint, api_key_secret_name=secret_name)


def process_records(
    records: Sequence[dict[str, Any]],
    *,
    publisher: AppSyncEventsPublisher,
    log: logging.Logger | None = None,
) -> dict[str, Any]:
    """Process one SQS batch and return the partial-batch response.

    Per record: malformed / another-component / unknown / unroutable records
    are permanently acked (no failure); routable records are published to
    every channel computed by :func:`channels_for_event`; a publish error
    reports only that record in ``batchItemFailures`` for redelivery.
    """
    active_logger = log or logger
    failures: list[dict[str, str]] = []
    parsed: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for record in records:
        try:
            detail = _parse_record(record)
        except PermanentRejectError as exc:
            active_logger.warning(
                "permanent reject: messageId=%s reason=%s",
                record.get("messageId"),
                str(exc),
            )
            continue
        if not _is_project_management(detail) or not _event_type_of(detail):
            active_logger.warning(
                "permanent reject: messageId=%s reason=non-project-management event",
                record.get("messageId"),
            )
            continue
        if not isinstance(detail.get("data"), dict):
            active_logger.warning(
                "permanent reject: messageId=%s reason=missing data envelope",
                record.get("messageId"),
            )
            continue
        parsed.append((record, detail))

    hints = _build_task_project_hints([detail for _, detail in parsed])

    for record, detail in parsed:
        event_type = _event_type_of(detail)
        if event_type not in ROUTED_EVENT_TYPES:
            # e.g. a hub canary or a future event type — ack without retry.
            active_logger.info(
                "ignored event type=%s messageId=%s",
                event_type,
                record.get("messageId"),
            )
            continue
        hint: str | None = None
        if event_type == "ProjectTaskStateChangeEvent":
            task_id = _task_id_of(detail)
            if task_id is not None:
                hint = hints.get(task_id)
        channels = channels_for_event(detail, project_id_hint=hint)
        if not channels:
            active_logger.info(
                "no routable target type=%s subject=%s messageId=%s",
                event_type,
                detail.get("subject"),
                record.get("messageId"),
            )
            continue
        payload = payload_for_event(detail)
        try:
            for channel in channels:
                publisher.publish(channel, payload)
        except Exception as exc:  # noqa: BLE001 — transient: report for redelivery
            # Never log the payload or the API key; type + channel are enough.
            active_logger.warning(
                "publish failed type=%s subject=%s channels=%d error=%s",
                event_type,
                detail.get("subject"),
                len(channels),
                type(exc).__name__,
            )
            failures.append({"itemIdentifier": str(record.get("messageId", ""))})
            continue
        active_logger.info(
            "published type=%s subject=%s channels=%d",
            event_type,
            detail.get("subject"),
            len(channels),
        )
    return {"batchItemFailures": failures}


def lambda_handler(event: dict[str, Any] | None, context: Any) -> dict[str, Any]:
    """SQS event-source entry (batch 10, ReportBatchItemFailures)."""
    records = event.get("Records", []) if isinstance(event, dict) else []
    if not isinstance(records, list) or not records:
        return {"batchItemFailures": []}
    publisher = build_publisher()
    return process_records(records, publisher=publisher)
