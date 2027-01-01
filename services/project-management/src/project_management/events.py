"""Event publication: EventSpec construction and the outbox → publish ordering
(design §1 Events / D10 — task 5.1).

Exactly **one** :class:`~galaxy_common.events.EventSpec` per effect:

- the consumer emits the order-fed events (``CustomerProjectCreateEvent`` —
  only for a **new** project; ``MilestoneStateChangeEvent`` — only for a
  **new** milestone, and only when a milestone's state or jeopardy actually
  changed);
- the write handlers emit ``CustomerProjectStateChangeEvent`` (project patch),
  ``RaItemStateChangeEvent`` and ``ProjectTaskStateChangeEvent`` (status
  transition);
- the appointment command handlers (add-project-reporting-and-appointments,
  design D8) emit ``AppointmentCreateEvent`` (exactly one per booked
  appointment — the **full** created resource) and
  ``AppointmentStateChangeEvent`` (exactly one per **accepted** status
  transition). A **reschedule** (no state change) and every **rejected**
  change (400/403/409) publish **nothing** — the outbox row is written only
  inside the successful transaction.

**Zero events for a rejected change** (400/403/409 paths emit nothing — the
outbox row is written in the same transaction as the change, so a rolled-back
transaction publishes nothing).

The outbox row is written **inside the same DSQL transaction** as the change
(:class:`~galaxy_common.events.OutboxWriter`, ``assert_no_secrets`` before the
row — T7), then published right after commit through the hub publish boundary
(ADR-0001) with the dedicated M2M token (:mod:`project_management.m2m`).
Publication is **at-least-once**: on ``HubPublishError`` the caller logs and
moves on — the hub sweeper republishes the row (retry ownership is layered,
AGENTS.md §2.4). Consumers dedupe on ``eventId`` (== envelope ``id`` ==
outbox row id).

Envelope invariants (contracts/asyncapi/project-management.yaml):
``type = galaxy.project-management.<TmfEventType>``, ``source =
urn:galaxy:project-management``, ``subject`` = the resource id,
``correlationid`` always and ``orderid`` where an order tie exists (project
created from / milestone derived from an order; **never** for the two
appointment events — D8: neither event name contains ``Order`` and
appointments carry no order tie), ``data.eventId`` == envelope ``id``.
Payloads carry **ids + states only** — never secrets, never RAID/task
content in full (T7). The appointment **create** event carries the full
created resource (contract › AppointmentCreateEventBody — one definition,
no drift); participant names are display strings, never secrets (R10).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from galaxy_common.db import ConnectionProvider, Executor
from galaxy_common.events import EventSpec, OutboxRow, OutboxWriter
from galaxy_common.observability import get_correlation
from galaxy_common.outbox import OutboxBinding

from project_management import deps, domain

__all__ = [
    "APPOINTMENT_CREATE",
    "APPOINTMENT_STATE_CHANGE",
    "COMPONENT",
    "CUSTOMER_PROJECT_ASSIGNMENT_CHANGE",
    "CUSTOMER_PROJECT_CREATE",
    "CUSTOMER_PROJECT_STATE_CHANGE",
    "DOCUMENT_CREATE",
    "DOCUMENT_VERSION_CREATE",
    "MILESTONE_STATE_CHANGE",
    "NOTE_CREATE",
    "NOTE_DELETE",
    "OUTBOX",
    "OUTBOX_TABLE",
    "PROJECT_CHECKLIST_STATE_CHANGE",
    "PROJECT_SITE_STATE_CHANGE",
    "PROJECT_TASK_ASSIGNMENT_CHANGE",
    "PROJECT_TASK_STATE_CHANGE",
    "RA_ITEM_STATE_CHANGE",
    "RELEASE_CREATE",
    "RELEASE_STATE_CHANGE",
    "ROLLOUT_GROUP_CREATE",
    "ROLLOUT_GROUP_STATE_CHANGE",
    "SITE_STATE_CHANGE",
    "appointment_create_spec",
    "appointment_state_change_spec",
    "appointment_to_resource",
    "document_create_spec",
    "document_to_resource",
    "document_version_create_spec",
    "document_version_to_resource",
    "milestone_state_change_spec",
    "milestone_to_resource",
    "note_create_spec",
    "note_delete_spec",
    "note_to_resource",
    "project_assignment_change_spec",
    "project_checklist_state_change_spec",
    "project_create_spec",
    "project_site_state_change_spec",
    "project_state_change_spec",
    "project_task_assignment_change_spec",
    "project_task_state_change_spec",
    "project_to_resource",
    "publish_rows",
    "ra_item_state_change_spec",
    "ra_item_to_resource",
    "release_create_spec",
    "release_member_site_to_resource",
    "release_state_change_spec",
    "release_to_resource",
    "requirement_to_resource",
    "rollout_group_create_spec",
    "rollout_group_member_site_to_resource",
    "rollout_group_state_change_spec",
    "rollout_group_to_resource",
    "site_state_change_spec",
    "site_to_resource",
    "status_report_to_resource",
    "task_to_resource",
    "unassigned_queue_entry_to_resource",
    "write_appointment_create_event",
    "write_appointment_state_change_event",
    "write_checklist_state_change_event",
    "write_document_change_event",
    "write_milestone_state_change_event",
    "write_note_create_event",
    "write_note_delete_event",
    "write_project_assignment_change_event",
    "write_project_create_event",
    "write_project_site_state_change_event",
    "write_project_state_change_event",
    "write_ra_item_state_change_event",
    "write_release_create_event",
    "write_release_state_change_event",
    "write_rollout_group_create_event",
    "write_rollout_group_state_change_event",
    "write_site_state_change_event",
    "write_task_assignment_change_event",
    "write_task_state_change_event",
]

#: The publishing component (envelope ``source`` = ``urn:galaxy:<component>``).
COMPONENT = "project-management"

#: The component-prefixed outbox table (m-0027/D9 resolution; added to the
#: hub sweeper's ``GALAXY_OUTBOX_TABLES`` registry).
OUTBOX_TABLE = "project_outbox"

#: The seven event types (contracts/asyncapi/project-management.yaml).
CUSTOMER_PROJECT_CREATE = "CustomerProjectCreateEvent"
CUSTOMER_PROJECT_STATE_CHANGE = "CustomerProjectStateChangeEvent"
MILESTONE_STATE_CHANGE = "MilestoneStateChangeEvent"
RA_ITEM_STATE_CHANGE = "RaItemStateChangeEvent"
PROJECT_TASK_STATE_CHANGE = "ProjectTaskStateChangeEvent"
#: add-project-reporting-and-appointments (design D8): neither event name
#: contains ``Order`` and appointments carry no order tie, so neither event
#: carries the ``orderid`` extension.
APPOINTMENT_CREATE = "AppointmentCreateEvent"
APPOINTMENT_STATE_CHANGE = "AppointmentStateChangeEvent"
#: add-pm-assignment-and-checklists (design D10; contracts/asyncapi
#: project-management.yaml 1.2.0): the three PM-workspace event types. Each
#: ``data.event`` body is **flat** (the contract's ``<EventType>Body`` is not
#: resource-wrapped, unlike the delivered state-change bodies).
CUSTOMER_PROJECT_ASSIGNMENT_CHANGE = "CustomerProjectAssignmentChangeEvent"
PROJECT_TASK_ASSIGNMENT_CHANGE = "ProjectTaskAssignmentChangeEvent"
PROJECT_CHECKLIST_STATE_CHANGE = "ProjectChecklistStateChangeEvent"
#: add-four-date-model (design › Events; contracts/asyncapi
#: project-management.yaml 1.3.0): the site date / derived-status transition
#: event. One per transition; ``subject`` is the site id.
SITE_STATE_CHANGE = "SiteStateChangeEvent"

#: add-project-hierarchy-model (design › Contracts › events; contracts/asyncapi
#: project-management.yaml 1.3.0): the rollout-group event types. Neither is
#: order-tied, so neither carries the ``orderid`` extension; each is written
#: through the transactional outbox and published exactly once per change.
ROLLOUT_GROUP_CREATE = "RolloutGroupCreateEvent"
ROLLOUT_GROUP_STATE_CHANGE = "RolloutGroupStateChangeEvent"
#: task 2.2 — the release and site release-state event types (contracts/asyncapi
#: project-management.yaml 1.3.0). Not order-tied — no ``orderid`` extension.
RELEASE_CREATE = "ReleaseCreateEvent"
RELEASE_STATE_CHANGE = "ReleaseStateChangeEvent"
PROJECT_SITE_STATE_CHANGE = "ProjectSiteStateChangeEvent"

#: The writer for this component's outbox table (validated table name).
_writer = OutboxWriter(OUTBOX_TABLE)

#: The shared post-commit publish tail bound to this component's outbox
#: (galaxy_common.outbox — ADR-0032).
OUTBOX = OutboxBinding(table=OUTBOX_TABLE, publisher=deps.get_publisher)


def _id_text(value: Any) -> str | None:
    """Render a database id as the string the contracts' JSON payloads require.

    psycopg returns ``uuid.UUID`` for the uuid columns (``owner_group_id``,
    ``previous_owner_group_id``, ``target_group_id`` and the uuid primary keys);
    a raw UUID in a resource body or CloudEvents payload fails JSON
    serialization (D-1). ``None`` stays ``None`` (nullable ids are omitted by
    ``without_none`` or emitted as JSON null where the contract says so)."""
    return str(value) if value is not None else None


# --------------------------------------------------------------------------
# Resource mapping (shared by the event bodies and the read handlers)
# --------------------------------------------------------------------------


def project_to_resource(
    row: dict[str, Any],
    base_path: str,
    *,
    owner_display_name: str | None = None,
    owner_group_name: str | None = None,
) -> dict[str, Any]:
    """The ``CustomerProject`` resource (contract › CustomerProject).

    add-pm-assignment-and-checklists (M01): the resource carries ``ownerUserId``
    (nullable — **null while the project sits in the unassigned queue**; changed
    only through the claim/assign/transfer commands and rule-based assignment,
    never through PATCH) and ``executionReadiness`` (``pending | ready``).
    ``ownerUserId`` is explicitly nullable and meaningful, so it is always
    present (the platform's omit-None convention does not apply to it);
    ``executionReadiness`` defaults to ``pending``.

    assign-projects-through-user-groups (task 4.1; contract › CustomerProject
    1.6.0): one owner at a time — a user group (``ownerGroupId`` with
    ``ownerUserId`` null) or a person (``ownerUserId`` with no group fields).
    ``ownerDisplayName`` is the owner label the caller resolved from the
    identity directory, in its own field (the directory display name for a
    person, the owning group's name for a group; omitted while unassigned), and
    ``ownerGroupName`` is the owning group's name (group-owned only). A
    group-owned row with no label passed falls back to the group's name."""
    resource_id = str(row["id"])
    group_id = _id_text(row.get("owner_group_id"))
    label = owner_display_name
    if group_id is not None and label is None:
        label = owner_group_name
    resource = domain.without_none(
        {
            "id": resource_id,
            "href": f"{base_path}/customerProject/{resource_id}",
            "@type": "CustomerProject",
            "name": row["name"],
            "description": row.get("description"),
            "customerExternalId": row["customer_external_id"],
            "state": row["state"],
            "source": row["source"],
            "createdDate": domain.iso(row.get("created_at")),
            "lastUpdated": domain.iso(row.get("updated_at")),
            # assign-projects-through-user-groups (task 4.1; contract ›
            # CustomerProjectFields 1.6.0): omitted when null (group-owned and
            # unassigned rows carry no group owner / no label). The uuid column
            # ids are rendered as strings (D-1).
            "ownerGroupId": group_id,
            "ownerGroupName": owner_group_name,
            "ownerDisplayName": label,
        }
    )
    resource["ownerUserId"] = _id_text(row.get("owner_user_id"))
    resource["executionReadiness"] = row.get("execution_readiness") or "pending"
    return resource


def unassigned_queue_entry_to_resource(
    row: dict[str, Any], base_path: str
) -> dict[str, Any]:
    """The ``UnassignedQueueEntry`` resource (contract › UnassignedQueueEntry) —
    the summary-only entry the ``unassignedQueue`` collection lists: project id,
    name, description, customer reference, state, readiness and timestamps, and
    **no sites, tasks or other project detail** (no ``source``/``ownerUserId``).
    ``executionReadiness`` is always present (default ``pending``), like the
    project resource; ``href`` points at the project URI (a queue entry does not
    grant access to it)."""
    resource_id = str(row["id"])
    resource = domain.without_none(
        {
            "id": resource_id,
            "href": f"{base_path}/customerProject/{resource_id}",
            "@type": "UnassignedQueueEntry",
            "name": row["name"],
            "description": row.get("description"),
            "customerExternalId": row["customer_external_id"],
            "state": row["state"],
            "createdDate": domain.iso(row.get("created_at")),
            "lastUpdated": domain.iso(row.get("updated_at")),
        }
    )
    resource["executionReadiness"] = row.get("execution_readiness") or "pending"
    return resource


def site_to_resource(
    row: dict[str, Any], base_path: str, services: list[dict[str, Any]]
) -> dict[str, Any]:
    """The ``ProjectSite`` resource (contract › ProjectSite). ``services`` are
    the per-site ``SiteService`` entries (the order items of the orders
    covering the site, with their rolled-up fulfillment status)."""
    resource_id = str(row["id"])
    return domain.without_none(
        {
            "id": resource_id,
            "href": f"{base_path}/projectSite/{resource_id}",
            "@type": "ProjectSite",
            "customerProjectId": str(row["customer_project_id"]),
            "siteCode": row["site_code"],
            "siteName": row["site_name"],
            "rolledUpStatus": row["rolled_up_status"],
            "services": services or None,
            "lastUpdated": domain.iso(row.get("updated_at")),
        }
    )


def milestone_to_resource(
    row: dict[str, Any], base_path: str, order_id: str | None
) -> dict[str, Any]:
    """The ``Milestone`` resource (contract › Milestone). ``order_id`` is the
    TMF622 order id (the ``project_order.order_id`` of the milestone's
    order link)."""
    resource_id = str(row["id"])
    return domain.without_none(
        {
            "id": resource_id,
            "href": f"{base_path}/milestone/{resource_id}",
            "@type": "Milestone",
            "customerProjectId": str(row["customer_project_id"]),
            "orderId": order_id,
            "name": row.get("name"),
            "dueDate": domain.iso(row.get("due_date")),
            "state": row["state"],
            "jeopardy": row["jeopardy"],
            "jeopardyReason": row.get("jeopardy_reason"),
            "achievedDate": domain.iso(row.get("achieved_at")),
            "createdDate": domain.iso(row.get("created_at")),
            "lastUpdated": domain.iso(row.get("updated_at")),
        }
    )


def ra_item_to_resource(row: dict[str, Any], base_path: str) -> dict[str, Any]:
    """The ``RaItem`` resource (contract › RaItem)."""
    resource_id = str(row["id"])
    return domain.without_none(
        {
            "id": resource_id,
            "href": f"{base_path}/raItem/{resource_id}",
            "@type": "RaItem",
            "customerProjectId": str(row["customer_project_id"]),
            "siteId": str(row["site_id"]) if row.get("site_id") else None,
            "raType": row["ra_type"],
            "title": row["title"],
            "description": row.get("description"),
            "owner": row["owner"],
            "status": row["status"],
            "dueDate": domain.iso(row.get("due_date")),
            "transitions": row.get("transitions") or [],
            "createdDate": domain.iso(row.get("created_at")),
            "lastUpdated": domain.iso(row.get("updated_at")),
        }
    )


def task_to_resource(
    row: dict[str, Any],
    base_path: str,
    *,
    owner_display_name: str | None = None,
) -> dict[str, Any]:
    """The ``ProjectTask`` resource (contract › ProjectTask).

    add-pm-assignment-and-checklists (M03): ``owner`` is relaxed to nullable
    (a task on an unassigned project has no owner) and dropped from ``required``
    — so it is **always present** (``null`` for an owner-less task), unlike the
    omit-None convention for the other optional attributes.

    assign-projects-through-user-groups (task 4.1; contract › ProjectTask
    1.6.0): ``ownerDisplayName`` is the owner label the caller resolved in its
    own field, omitted when absent (an owner-less task has no label)."""
    resource_id = str(row["id"])
    resource = domain.without_none(
        {
            "id": resource_id,
            "href": f"{base_path}/projectTask/{resource_id}",
            "@type": "ProjectTask",
            "customerProjectId": str(row["customer_project_id"]),
            "siteId": str(row["site_id"]) if row.get("site_id") else None,
            "title": row["title"],
            "description": row.get("description"),
            "owner": row.get("owner"),
            "ownerDisplayName": owner_display_name,
            "status": row["status"],
            "dueDate": domain.iso(row.get("due_date")),
            "transitions": row.get("transitions") or [],
            "createdDate": domain.iso(row.get("created_at")),
            "lastUpdated": domain.iso(row.get("updated_at")),
        }
    )
    resource["owner"] = row.get("owner")
    return resource


def appointment_to_resource(row: dict[str, Any], base_path: str) -> dict[str, Any]:
    """The ``Appointment`` resource (contract › Appointment — TMF646 v4
    shape). Shared by the read handlers and the ``AppointmentCreateEvent``
    body (one definition, no drift — D8). The TMF646 opaque parts
    (``related_party`` / ``related_place`` / ``related_entity``) and the
    ``transitions`` log ride as jsonb (deserialized by the connector).

    The additive readOnly source-attribution fields (add-appointment-flowback,
    D6): ``source`` (``native`` for a row without attribution — the delivered
    DEFAULT), ``sourceSystemId`` / ``sourceExternalRef`` (null for native rows
    — omitted by the platform convention). They flow automatically into every
    ``fields=`` selection and into the create/get/list responses."""
    resource_id = str(row["id"])
    return domain.without_none(
        {
            "id": resource_id,
            "href": f"{base_path}/appointment/{resource_id}",
            "@type": "Appointment",
            "customerProjectId": str(row["customer_project_id"]),
            "siteId": str(row["site_id"]) if row.get("site_id") else None,
            "category": row.get("category"),
            "description": row.get("description"),
            "status": row["status"],
            "validFor": {
                "start": domain.iso(row.get("valid_for_start")),
                "end": domain.iso(row.get("valid_for_end")),
            },
            "relatedParty": row.get("related_party") or [],
            "relatedPlace": row.get("related_place") or None,
            "relatedEntity": row.get("related_entity") or [],
            "transitions": row.get("transitions") or [],
            "source": row.get("source") or "native",
            "sourceSystemId": row.get("source_system_id"),
            "sourceExternalRef": row.get("source_external_ref"),
            "createdDate": domain.iso(row.get("created_at")),
            "lastUpdated": domain.iso(row.get("updated_at")),
        }
    )


def status_report_to_resource(row: dict[str, Any], base_path: str) -> dict[str, Any]:
    """The ``StatusReport`` resource (contract › StatusReport) — an immutable
    instance; ``snapshot`` is the stored typed read model (jsonb)."""
    resource_id = str(row["id"])
    return domain.without_none(
        {
            "id": resource_id,
            "href": f"{base_path}/statusReport/{resource_id}",
            "@type": "StatusReport",
            "customerProjectId": str(row["customer_project_id"]),
            "generatedAt": domain.iso(row.get("generated_at")),
            "snapshot": row.get("snapshot") or {},
        }
    )


# --------------------------------------------------------------------------
# EventSpec construction (pure)
# --------------------------------------------------------------------------


def project_create_spec(
    *, row: dict[str, Any], base_path: str, order_id: str | None
) -> EventSpec:
    """``CustomerProjectCreateEvent`` — carries the **full** created
    ``customerProject`` resource (contract ›
    CustomerProjectCreateEventBody). ``subject`` = the project id;
    ``orderid`` = the order when the project was created from an order (D10)."""
    return EventSpec(
        component=COMPONENT,
        event_type=CUSTOMER_PROJECT_CREATE,
        subject=str(row["id"]),
        event={"customerProject": project_to_resource(row, base_path)},
        order_id=order_id,
    )


def project_state_change_spec(*, row: dict[str, Any]) -> EventSpec:
    """``CustomerProjectStateChangeEvent`` — ``{id, state}`` (contract ›
    CustomerProjectStateChangeEventBody). ``subject`` = the project id; no
    ``orderid`` (a manual state change has no order tie)."""
    return EventSpec(
        component=COMPONENT,
        event_type=CUSTOMER_PROJECT_STATE_CHANGE,
        subject=str(row["id"]),
        event={"customerProject": {"id": str(row["id"]), "state": row["state"]}},
        order_id=None,
    )


def project_assignment_change_spec(
    *,
    project_id: str,
    customer_external_id: str | None,
    previous_owner_user_id: str | None,
    owner_user_id: str | None,
    mode: str,
    actor_user_id: str,
    assigned_at: datetime,
    previous_owner_group_id: str | None = None,
    owner_group_id: str | None = None,
    order_id: str | None = None,
) -> EventSpec:
    """``CustomerProjectAssignmentChangeEvent`` (contract ›
    CustomerProjectAssignmentChangeEventBody — a **flat** body, not
    resource-wrapped). ``subject`` = the project id; ``orderid`` where the
    project's originating order is known (optional; the creation path passes
    it, a manual command has no order tie at command time).

    assign-projects-through-user-groups (task 4.1; contract ›
    CustomerProjectAssignmentChangeEventBody 1.4.0): the owner is one of a
    person or a user group, so the body carries the **nullable pairs**
    ``previousOwnerUserId`` / ``previousOwnerGroupId`` and ``ownerUserId`` /
    ``ownerGroupId`` — all four always present (a claim from a group's queue
    carries ``previousOwnerGroupId`` and a null ``previousOwnerUserId``). Only
    identifiers and the mode ride the payload: no display name, email or token
    ever enters it (threat-model T7)."""
    project_id_text = str(project_id)
    assignment: dict[str, Any] = {
        "previousOwnerUserId": _id_text(previous_owner_user_id),
        "previousOwnerGroupId": _id_text(previous_owner_group_id),
        "ownerUserId": _id_text(owner_user_id),
        "ownerGroupId": _id_text(owner_group_id),
        "mode": mode,
        "actorUserId": str(actor_user_id),
        "assignedAt": assigned_at.isoformat(),
    }
    event: dict[str, Any] = {
        "customerProjectId": project_id_text,
        "assignment": assignment,
    }
    if customer_external_id is not None:
        event["customerExternalId"] = str(customer_external_id)
    return EventSpec(
        component=COMPONENT,
        event_type=CUSTOMER_PROJECT_ASSIGNMENT_CHANGE,
        subject=project_id_text,
        event=event,
        order_id=_id_text(order_id),
    )


def project_task_assignment_change_spec(
    *,
    task_id: str,
    project_id: str,
    action: str,
    previous_owner_user_id: str | None,
    owner_user_id: str | None,
    status: str | None,
    actor_user_id: str,
    changed_at: datetime,
    order_id: str | None = None,
) -> EventSpec:
    """``ProjectTaskAssignmentChangeEvent`` (contract ›
    ProjectTaskAssignmentChangeEventBody — a **flat** body). ``subject`` = the
    task id. A recall carries ``ownerUserId: null`` + ``status: "open"`` +
    ``action: "recalled"`` and is published **together with exactly one**
    delivered ``ProjectTaskStateChangeEvent`` (status ``open``) in the same
    transaction (D-RECALL-EVENTS, superseding m-1529)."""
    event: dict[str, Any] = {
        "projectTaskId": task_id,
        "customerProjectId": project_id,
        "action": action,
        "actorUserId": actor_user_id,
        "changedAt": changed_at.isoformat(),
    }
    if previous_owner_user_id is not None:
        event["previousOwnerUserId"] = previous_owner_user_id
    # ownerUserId is always present (null on a recall — the pinned payload).
    event["ownerUserId"] = owner_user_id
    # status is carried on a recall ("open"); null otherwise (the contract).
    if status is not None:
        event["status"] = status
    return EventSpec(
        component=COMPONENT,
        event_type=PROJECT_TASK_ASSIGNMENT_CHANGE,
        subject=task_id,
        event=event,
        order_id=order_id,
    )


def project_checklist_state_change_spec(
    *,
    checklist_id: str,
    project_id: str,
    kind: str,
    item_id: str,
    completed_by_user_id: str,
    completed_at: datetime,
    order_id: str | None = None,
) -> EventSpec:
    """``ProjectChecklistStateChangeEvent`` (contract ›
    ProjectChecklistStateChangeEventBody — a **flat** body). ``subject`` = the
    project's **checklist** id (per the spec scenario); the completed item is
    named in the body."""
    event: dict[str, Any] = {
        "projectChecklistId": checklist_id,
        "customerProjectId": project_id,
        "kind": kind,
        "projectChecklistItemId": item_id,
        "state": "complete",
        "completedByUserId": completed_by_user_id,
        "completedAt": completed_at.isoformat(),
    }
    return EventSpec(
        component=COMPONENT,
        event_type=PROJECT_CHECKLIST_STATE_CHANGE,
        subject=checklist_id,
        event=event,
        order_id=order_id,
    )


def _first_present(row: dict[str, Any], *keys: str) -> Any:
    """The first non-None value among ``keys`` (legacy-column fallback for the
    lazy backfilled date columns)."""
    for key in keys:
        value = row.get(key)
        if value is not None:
            return value
    return None


def milestone_state_change_spec(
    *, row: dict[str, Any], order_id: str | None
) -> EventSpec:
    """``MilestoneStateChangeEvent`` — the milestone id and its changed fields
    (contract › MilestoneStateChangeEventBody). ``subject`` = the milestone
    id; ``orderid`` = the milestone's order (D10).

    add-four-date-model (task 4.2): the body carries the four dates
    (``requestedDate``, ``committedDate``, ``forecastDate`` — the effective
    forecast, an active override replacing the computed one — and
    ``actualDate``), the SLA basis date and source, the ``derivedStatus`` and
    the ``forecastOverridden`` flag. The override ``reason`` (untrusted free
    text) is **never** included. Legacy/lazy rows fall back to the retained
    ``due_date`` (requested) and ``achieved_at`` (actual) columns."""
    body: dict[str, Any] = {"id": str(row["id"]), "state": row["state"]}
    if row.get("jeopardy") is not None:
        body["jeopardy"] = row["jeopardy"]
    if row.get("jeopardy_reason") is not None:
        body["jeopardyReason"] = row["jeopardy_reason"]
    override_date = row.get("forecast_override_date")
    body["requestedDate"] = domain.iso(
        _first_present(row, "requested_date", "due_date")
    )
    body["committedDate"] = domain.iso(row.get("committed_date"))
    body["forecastDate"] = domain.iso(
        override_date
        if override_date is not None
        else row.get("computed_forecast_date")
    )
    body["actualDate"] = domain.iso(_first_present(row, "actual_date", "achieved_at"))
    body["slaBasisDate"] = domain.iso(row.get("sla_basis_date"))
    body["slaBasisSource"] = row.get("sla_basis_source")
    body["derivedStatus"] = row.get("derived_status")
    body["forecastOverridden"] = override_date is not None
    return EventSpec(
        component=COMPONENT,
        event_type=MILESTONE_STATE_CHANGE,
        subject=str(row["id"]),
        event={"milestone": body},
        order_id=order_id,
    )


def site_state_change_spec(*, row: dict[str, Any], order_id: str | None) -> EventSpec:
    """``SiteStateChangeEvent`` (add-four-date-model, task 4.2) — the project
    site id, its four dates, SLA basis date and source, site lead time,
    derived status and rolled-up status (contract ›
    SiteStateChangeEventBody). ``subject`` = the site id; ``orderid`` where
    the transition is tied to an order."""
    site: dict[str, Any] = {
        "id": str(row["id"]),
        "requestedDate": domain.iso(row.get("requested_date")),
        "committedDate": domain.iso(row.get("committed_date")),
        "forecastDate": domain.iso(row.get("computed_forecast_date")),
        "actualDate": domain.iso(row.get("actual_date")),
        "slaBasisDate": domain.iso(row.get("sla_basis_date")),
        "slaBasisSource": row.get("sla_basis_source"),
        "siteLeadTimeDays": row.get("site_lead_time_days"),
        "derivedStatus": row.get("derived_status"),
    }
    if row.get("customer_project_id") is not None:
        site["customerProjectId"] = str(row["customer_project_id"])
    if row.get("rolled_up_status") is not None:
        site["rolledUpStatus"] = row["rolled_up_status"]
    return EventSpec(
        component=COMPONENT,
        event_type=SITE_STATE_CHANGE,
        subject=str(row["id"]),
        event={"site": site},
        order_id=order_id,
    )


def ra_item_state_change_spec(*, row: dict[str, Any]) -> EventSpec:
    """``RaItemStateChangeEvent`` — ``{id, status}`` (contract ›
    RaItemStateChangeEventBody). ``subject`` = the RAID item id."""
    return EventSpec(
        component=COMPONENT,
        event_type=RA_ITEM_STATE_CHANGE,
        subject=str(row["id"]),
        event={"raItem": {"id": str(row["id"]), "status": row["status"]}},
        order_id=None,
    )


def project_task_state_change_spec(*, row: dict[str, Any]) -> EventSpec:
    """``ProjectTaskStateChangeEvent`` — ``{id, status}`` (contract ›
    ProjectTaskStateChangeEventBody). ``subject`` = the task id."""
    return EventSpec(
        component=COMPONENT,
        event_type=PROJECT_TASK_STATE_CHANGE,
        subject=str(row["id"]),
        event={"projectTask": {"id": str(row["id"]), "status": row["status"]}},
        order_id=None,
    )


def appointment_create_spec(*, row: dict[str, Any], base_path: str) -> EventSpec:
    """``AppointmentCreateEvent`` — the **full** created ``appointment``
    resource (contract › AppointmentCreateEventBody — referenced from the
    OpenAPI schema, one definition). ``subject`` = the appointment id;
    **no ``orderid``** (D8 — appointments carry no order tie)."""
    return EventSpec(
        component=COMPONENT,
        event_type=APPOINTMENT_CREATE,
        subject=str(row["id"]),
        event={"appointment": appointment_to_resource(row, base_path)},
        order_id=None,
    )


def appointment_state_change_spec(*, row: dict[str, Any]) -> EventSpec:
    """``AppointmentStateChangeEvent`` — ``{appointment: {id, status}}``
    (contract › AppointmentStateChangeEventBody, mirroring the
    ``MilestoneStateChangeEvent`` shape). ``subject`` = the appointment id;
    **no ``orderid``** (D8)."""
    return EventSpec(
        component=COMPONENT,
        event_type=APPOINTMENT_STATE_CHANGE,
        subject=str(row["id"]),
        event={"appointment": {"id": str(row["id"]), "status": row["status"]}},
        order_id=None,
    )


# --------------------------------------------------------------------------
# add-project-hierarchy-model — rollout-group resources and events (task 2.1;
# design › Contracts › events; contracts/asyncapi/project-management.yaml
# 1.3.0). Shared by the read handlers and the event bodies (one definition, no
# drift). Not order-tied — no ``orderid`` extension.
# --------------------------------------------------------------------------


def rollout_group_member_site_to_resource(row: dict[str, Any]) -> dict[str, Any]:
    """One member site of a rollout group (contract ›
    ``RolloutGroupMemberSite``): the site id, code and optional name/release
    state. Shared by the read handlers and both event bodies."""
    return domain.without_none(
        {
            "id": str(row["id"]),
            "siteCode": row["site_code"],
            "siteName": row.get("site_name"),
            "releaseState": row.get("release_state"),
        }
    )


def rollout_group_to_resource(
    row: dict[str, Any], member_site_rows: list[dict[str, Any]], base_path: str
) -> dict[str, Any]:
    """The ``RolloutGroup`` resource (contract › RolloutGroup). A group without
    an own PM is governed by the project's PM, so ``ownProjectManagerUserId``
    is always present (``null`` when unmanaged — a meaningful value, like the
    project's ``ownerUserId``); ``memberSites`` is always present (``[]`` when
    the group has no sites)."""
    resource_id = str(row["id"])
    resource = domain.without_none(
        {
            "id": resource_id,
            "href": f"{base_path}/rolloutGroup/{resource_id}",
            "@type": "RolloutGroup",
            "customerProjectId": str(row["customer_project_id"]),
            "customerExternalId": row["customer_external_id"],
            "name": row["name"],
            "memberSites": [
                rollout_group_member_site_to_resource(member_site)
                for member_site in member_site_rows
            ],
            "createdDate": domain.iso(row.get("created_at")),
            "lastUpdated": domain.iso(row.get("updated_at")),
        }
    )
    resource["ownProjectManagerUserId"] = row.get("own_pm_user_id")
    return resource


def rollout_group_create_spec(
    *,
    row: dict[str, Any],
    member_site_rows: list[dict[str, Any]],
    base_path: str,
) -> EventSpec:
    """``RolloutGroupCreateEvent`` — the **full** created ``rolloutGroup``
    resource (contract › ``RolloutGroupCreateEventBody``). ``subject`` = the
    group id; no ``orderid`` (not order-tied)."""
    return EventSpec(
        component=COMPONENT,
        event_type=ROLLOUT_GROUP_CREATE,
        subject=str(row["id"]),
        event={
            "rolloutGroup": rollout_group_to_resource(row, member_site_rows, base_path)
        },
        order_id=None,
    )


def rollout_group_state_change_spec(
    *,
    group_id: str,
    name: str | None = None,
    own_pm_user_id: str | None = None,
    set_own_pm: bool = False,
    member_site_rows: list[dict[str, Any]] | None = None,
) -> EventSpec:
    """``RolloutGroupStateChangeEvent`` — the group id and its changed fields
    (contract › ``RolloutGroupStateChangeEventBody``): ``name`` on a rename,
    ``ownProjectManagerUserId`` (present with ``null`` when cleared) on an
    own-PM assign/clear, ``memberSites`` on a site membership change.
    ``subject`` = the group id; no ``orderid``."""
    body: dict[str, Any] = {"id": group_id}
    if name is not None:
        body["name"] = name
    if set_own_pm:
        # Always present on an assign/clear — null means "governed by the
        # project's PM".
        body["ownProjectManagerUserId"] = own_pm_user_id
    if member_site_rows is not None:
        body["memberSites"] = [
            rollout_group_member_site_to_resource(member_site)
            for member_site in member_site_rows
        ]
    return EventSpec(
        component=COMPONENT,
        event_type=ROLLOUT_GROUP_STATE_CHANGE,
        subject=group_id,
        event={"rolloutGroup": body},
        order_id=None,
    )


# --------------------------------------------------------------------------
# add-project-hierarchy-model — release resources and events (task 2.2; design
# › Contracts › events; contracts/asyncapi/project-management.yaml 1.3.0).
# Shared by the read handlers and the event bodies (one definition, no drift).
# Not order-tied — no ``orderid`` extension.
# --------------------------------------------------------------------------


def release_member_site_to_resource(row: dict[str, Any]) -> dict[str, Any]:
    """One member site of a release (contract › ``ReleaseMemberSite``) — the
    same shape as ``RolloutGroupMemberSite`` (id, code, optional name and
    release state); one mapper keeps the two bodies identical."""
    return rollout_group_member_site_to_resource(row)


def release_to_resource(
    row: dict[str, Any], member_site_rows: list[dict[str, Any]], base_path: str
) -> dict[str, Any]:
    """The ``Release`` resource (contract › Release). ``releasedDate`` is always
    present (``null`` while ``pending`` — a meaningful value, like the group's
    ``ownProjectManagerUserId``); ``sites`` is always present."""
    resource_id = str(row["id"])
    resource = domain.without_none(
        {
            "id": resource_id,
            "href": f"{base_path}/release/{resource_id}",
            "@type": "Release",
            "rolloutGroupId": str(row["rollout_group_id"]),
            "customerProjectId": str(row["customer_project_id"]),
            "state": row["state"],
            "sites": [
                release_member_site_to_resource(member_site)
                for member_site in member_site_rows
            ],
            "createdDate": domain.iso(row.get("created_at")),
            "lastUpdated": domain.iso(row.get("updated_at")),
        }
    )
    resource["releasedDate"] = domain.iso(row.get("released_at"))
    return resource


def release_create_spec(
    *,
    row: dict[str, Any],
    member_site_rows: list[dict[str, Any]],
    base_path: str,
) -> EventSpec:
    """``ReleaseCreateEvent`` — the **full** created ``release`` resource
    (contract › ``ReleaseCreateEventBody``). ``subject`` = the release id; no
    ``orderid``."""
    return EventSpec(
        component=COMPONENT,
        event_type=RELEASE_CREATE,
        subject=str(row["id"]),
        event={"release": release_to_resource(row, member_site_rows, base_path)},
        order_id=None,
    )


def release_state_change_spec(
    *, row: dict[str, Any], member_site_rows: list[dict[str, Any]]
) -> EventSpec:
    """``ReleaseStateChangeEvent`` — the release id, its state and membership
    (contract › ``ReleaseStateChangeEventBody``): one on a release (state
    ``released``) and one on a pending-release membership change.
    ``subject`` = the release id; no ``orderid``."""
    return EventSpec(
        component=COMPONENT,
        event_type=RELEASE_STATE_CHANGE,
        subject=str(row["id"]),
        event={
            "release": {
                "id": str(row["id"]),
                "state": row["state"],
                "sites": [
                    release_member_site_to_resource(member_site)
                    for member_site in member_site_rows
                ],
            }
        },
        order_id=None,
    )


def project_site_state_change_spec(
    *,
    site_id: str,
    release_state: str,
    previous_release_state: str,
) -> EventSpec:
    """``ProjectSiteStateChangeEvent`` — one site's release-state transition
    (contract › ``ProjectSiteStateChangeEventBody``). ``subject`` = the site
    id; no ``orderid``; the backfill migration emits none (a data migration,
    not a state change)."""
    return EventSpec(
        component=COMPONENT,
        event_type=PROJECT_SITE_STATE_CHANGE,
        subject=site_id,
        event={
            "projectSite": {
                "id": site_id,
                "releaseState": release_state,
                "previousReleaseState": previous_release_state,
            }
        },
        order_id=None,
    )


# --------------------------------------------------------------------------
# Same-transaction outbox writes (design D10)
# --------------------------------------------------------------------------


def _correlation_id() -> str:
    """The active request's correlation id (always populated on the command
    and consumer paths)."""
    correlation = get_correlation()
    return correlation.correlation_id if correlation else ""


def write_project_create_event(
    conn: Executor, *, row: dict[str, Any], base_path: str, order_id: str | None
) -> OutboxRow:
    """Write the ``CustomerProjectCreateEvent`` outbox row **inside the
    caller's transaction** (same connection as the project insert)."""
    return _writer.write(
        conn,
        project_create_spec(row=row, base_path=base_path, order_id=order_id),
        correlation_id=_correlation_id(),
    )


def write_project_state_change_event(
    conn: Executor, *, row: dict[str, Any]
) -> OutboxRow:
    """Write the ``CustomerProjectStateChangeEvent`` outbox row **inside the
    caller's transaction**."""
    return _writer.write(
        conn,
        project_state_change_spec(row=row),
        correlation_id=_correlation_id(),
    )


def write_project_assignment_change_event(
    conn: Executor,
    *,
    project_id: str,
    customer_external_id: str | None,
    previous_owner_user_id: str | None,
    owner_user_id: str | None,
    mode: str,
    actor_user_id: str,
    assigned_at: datetime,
    previous_owner_group_id: str | None = None,
    owner_group_id: str | None = None,
    order_id: str | None = None,
) -> OutboxRow:
    """Write the ``CustomerProjectAssignmentChangeEvent`` outbox row **inside
    the caller's transaction** — the same transaction as the conditional
    ownership update and its history row (D10). Rejected commands publish
    nothing (the row is written only inside the successful transaction). The
    group-owner pair (``previous_owner_group_id`` / ``owner_group_id``) rides
    the nullable owner fields (contract 1.4.0; ids and mode only)."""
    return _writer.write(
        conn,
        project_assignment_change_spec(
            project_id=project_id,
            customer_external_id=customer_external_id,
            previous_owner_user_id=previous_owner_user_id,
            previous_owner_group_id=previous_owner_group_id,
            owner_user_id=owner_user_id,
            owner_group_id=owner_group_id,
            mode=mode,
            actor_user_id=actor_user_id,
            assigned_at=assigned_at,
            order_id=order_id,
        ),
        correlation_id=_correlation_id(),
    )


def write_task_assignment_change_event(
    conn: Executor,
    *,
    task_id: str,
    project_id: str,
    action: str,
    previous_owner_user_id: str | None,
    owner_user_id: str | None,
    status: str | None,
    actor_user_id: str,
    changed_at: datetime,
    order_id: str | None = None,
) -> OutboxRow:
    """Write the ``ProjectTaskAssignmentChangeEvent`` outbox row **inside the
    caller's transaction** — every task owner change and recall (D4/D10). A
    recall publishes exactly one event of this type (owner null + status open +
    action recalled) **and** exactly one delivered
    ``ProjectTaskStateChangeEvent`` (status ``open``) in the same transaction
    (D-RECALL-EVENTS, superseding m-1529)."""
    return _writer.write(
        conn,
        project_task_assignment_change_spec(
            task_id=task_id,
            project_id=project_id,
            action=action,
            previous_owner_user_id=previous_owner_user_id,
            owner_user_id=owner_user_id,
            status=status,
            actor_user_id=actor_user_id,
            changed_at=changed_at,
            order_id=order_id,
        ),
        correlation_id=_correlation_id(),
    )


def write_checklist_state_change_event(
    conn: Executor,
    *,
    checklist_id: str,
    project_id: str,
    kind: str,
    item_id: str,
    completed_by_user_id: str,
    completed_at: datetime,
    order_id: str | None = None,
) -> OutboxRow:
    """Write the ``ProjectChecklistStateChangeEvent`` outbox row **inside the
    caller's transaction** — the same transaction as the item completion (D10).
    ``subject`` = the project's checklist id."""
    return _writer.write(
        conn,
        project_checklist_state_change_spec(
            checklist_id=checklist_id,
            project_id=project_id,
            kind=kind,
            item_id=item_id,
            completed_by_user_id=completed_by_user_id,
            completed_at=completed_at,
            order_id=order_id,
        ),
        correlation_id=_correlation_id(),
    )


def write_milestone_state_change_event(
    conn: Executor, *, row: dict[str, Any], order_id: str | None
) -> OutboxRow:
    """Write the ``MilestoneStateChangeEvent`` outbox row **inside the
    caller's transaction**."""
    return _writer.write(
        conn,
        milestone_state_change_spec(row=row, order_id=order_id),
        correlation_id=_correlation_id(),
    )


def write_site_state_change_event(
    conn: Executor, *, row: dict[str, Any], order_id: str | None
) -> OutboxRow:
    """Write the ``SiteStateChangeEvent`` outbox row **inside the caller's
    transaction** (one per site date / derived-status transition;
    add-four-date-model, task 4.2). ``subject`` is the site id; ``orderid``
    rides where the transition is tied to an order."""
    return _writer.write(
        conn,
        site_state_change_spec(row=row, order_id=order_id),
        correlation_id=_correlation_id(),
    )


def write_ra_item_state_change_event(
    conn: Executor, *, row: dict[str, Any]
) -> OutboxRow:
    """Write the ``RaItemStateChangeEvent`` outbox row **inside the caller's
    transaction**."""
    return _writer.write(
        conn,
        ra_item_state_change_spec(row=row),
        correlation_id=_correlation_id(),
    )


def write_task_state_change_event(conn: Executor, *, row: dict[str, Any]) -> OutboxRow:
    """Write the ``ProjectTaskStateChangeEvent`` outbox row **inside the
    caller's transaction**."""
    return _writer.write(
        conn,
        project_task_state_change_spec(row=row),
        correlation_id=_correlation_id(),
    )


def write_appointment_create_event(
    conn: Executor, *, row: dict[str, Any], base_path: str
) -> OutboxRow:
    """Write the ``AppointmentCreateEvent`` outbox row **inside the caller's
    transaction** (same connection as the appointment insert — D8).
    ``assert_no_secrets`` runs on the full envelope before the row write
    (R10 — the writer guards it; participant names are display strings,
    never secrets, and no presigned URL or credential rides any payload)."""
    return _writer.write(
        conn,
        appointment_create_spec(row=row, base_path=base_path),
        correlation_id=_correlation_id(),
    )


def write_appointment_state_change_event(
    conn: Executor, *, row: dict[str, Any]
) -> OutboxRow:
    """Write the ``AppointmentStateChangeEvent`` outbox row **inside the
    caller's transaction** — only for an **accepted** transition (a rejected
    change rolls back with the transaction and publishes nothing)."""
    return _writer.write(
        conn,
        appointment_state_change_spec(row=row),
        correlation_id=_correlation_id(),
    )


def write_rollout_group_create_event(
    conn: Executor,
    *,
    row: dict[str, Any],
    member_site_rows: list[dict[str, Any]],
    base_path: str,
) -> OutboxRow:
    """Write the ``RolloutGroupCreateEvent`` outbox row **inside the caller's
    transaction** (same connection as the group insert — task 2.1). A rejected
    create never reaches this call; a duplicate under the same key replays
    without re-executing, so exactly one event is written per created group."""
    return _writer.write(
        conn,
        rollout_group_create_spec(
            row=row, member_site_rows=member_site_rows, base_path=base_path
        ),
        correlation_id=_correlation_id(),
    )


def write_rollout_group_state_change_event(
    conn: Executor,
    *,
    group_id: str,
    name: str | None = None,
    own_pm_user_id: str | None = None,
    set_own_pm: bool = False,
    member_site_rows: list[dict[str, Any]] | None = None,
) -> OutboxRow:
    """Write the ``RolloutGroupStateChangeEvent`` outbox row **inside the
    caller's transaction** — one per rename / own-PM assign-clear / site
    membership change. A rejected command rolls back and writes no row."""
    return _writer.write(
        conn,
        rollout_group_state_change_spec(
            group_id=group_id,
            name=name,
            own_pm_user_id=own_pm_user_id,
            set_own_pm=set_own_pm,
            member_site_rows=member_site_rows,
        ),
        correlation_id=_correlation_id(),
    )


def write_release_create_event(
    conn: Executor,
    *,
    row: dict[str, Any],
    member_site_rows: list[dict[str, Any]],
    base_path: str,
) -> OutboxRow:
    """Write the ``ReleaseCreateEvent`` outbox row **inside the caller's
    transaction** (same connection as the release insert — task 2.2). A
    rejected create never reaches this call; a duplicate under the same key
    replays without re-executing, so exactly one event is written per release."""
    return _writer.write(
        conn,
        release_create_spec(
            row=row, member_site_rows=member_site_rows, base_path=base_path
        ),
        correlation_id=_correlation_id(),
    )


def write_release_state_change_event(
    conn: Executor,
    *,
    row: dict[str, Any],
    member_site_rows: list[dict[str, Any]],
) -> OutboxRow:
    """Write the ``ReleaseStateChangeEvent`` outbox row **inside the caller's
    transaction** — one on the release command and one on a pending-release
    membership change. A rejected command rolls back and writes no row."""
    return _writer.write(
        conn,
        release_state_change_spec(row=row, member_site_rows=member_site_rows),
        correlation_id=_correlation_id(),
    )


def write_project_site_state_change_event(
    conn: Executor,
    *,
    site_id: str,
    release_state: str,
    previous_release_state: str,
) -> OutboxRow:
    """Write one ``ProjectSiteStateChangeEvent`` outbox row **inside the
    caller's transaction** — one per site whose release state changed on a
    release commit (``unreleased → released``). A refused release rolls back
    and writes none."""
    return _writer.write(
        conn,
        project_site_state_change_spec(
            site_id=site_id,
            release_state=release_state,
            previous_release_state=previous_release_state,
        ),
        correlation_id=_correlation_id(),
    )


# --------------------------------------------------------------------------
# Post-commit publish ordering (failure absorbed — the sweeper recovers)
# --------------------------------------------------------------------------


def publish_rows(
    rows: Sequence[OutboxRow], *, provider: ConnectionProvider | None
) -> None:
    """Publish the committed rows after the transaction; never raise.

    On success each row is marked published with the conditional
    ``UPDATE ... WHERE published_at IS NULL`` (publisher/sweeper races are
    effect-free). On ``HubPublishError`` — or a marking failure — the row
    stays unpublished and the hub sweeper recovers it; the change is
    unaffected (it already committed). Delegates to the shared tail
    (:class:`galaxy_common.outbox.OutboxBinding`)."""
    OUTBOX.publish(rows, provider=provider)


# --------------------------------------------------------------------------
# add-project-documents-and-notes — the four document/note events (design ›
# Events / D8; task 5.1). Exactly one outbox row per committed command, written
# in the **same DSQL transaction** as the change; rejected operations write no
# row (the transaction never commits). Payloads carry metadata only — no S3
# URLs, no file bytes, no secrets (the OutboxWriter's assert_no_secrets guard
# runs on the full envelope before the row).
# --------------------------------------------------------------------------

#: The four document/note event types (contracts/asyncapi
#: project-management.yaml — the contract's "eleven event types" line).
DOCUMENT_CREATE = "DocumentCreateEvent"
DOCUMENT_VERSION_CREATE = "DocumentVersionCreateEvent"
NOTE_CREATE = "NoteCreateEvent"
NOTE_DELETE = "NoteDeleteEvent"


def document_to_resource(
    header_row: dict[str, Any], version_row: dict[str, Any], base_path: str
) -> dict[str, Any]:
    """The ``Document`` resource (contract › Document) — the header at its
    current version. ``mimeType``/``fileName``/``sizeBytes`` come from the
    current version row; ``relatedParty`` is the version's author (the verified
    token subject). Shared by the read handlers and the ``DocumentCreateEvent``
    body (one definition, no drift)."""
    resource_id = str(header_row["id"])
    return domain.without_none(
        {
            "id": resource_id,
            "href": f"{base_path}/document/{resource_id}",
            "@type": "Document",
            "name": header_row["name"],
            "description": header_row.get("description"),
            "documentType": header_row["document_type"],
            "mimeType": version_row["mime_type"],
            "version": header_row["current_version"],
            "relatedParty": [{"id": version_row["author"], "role": "author"}],
            "customerProjectId": str(header_row["customer_project_id"]),
            "siteId": str(header_row["site_id"]) if header_row.get("site_id") else None,
            "orderId": str(header_row["order_id"])
            if header_row.get("order_id")
            else None,
            "fileName": version_row["file_name"],
            "sizeBytes": version_row["size_bytes"],
            "createdDate": domain.iso(header_row.get("created_at")),
            "lastUpdated": domain.iso(header_row.get("last_updated")),
        }
    )


def document_version_to_resource(
    version_row: dict[str, Any], *, document_id: str, base_path: str, current: bool
) -> dict[str, Any]:
    """The ``DocumentVersion`` resource (contract › DocumentVersion) — one
    immutable version; ``current`` is true when it is the header's current
    (highest) version."""
    return domain.without_none(
        {
            "id": str(version_row["id"]),
            "href": (
                f"{base_path}/document/{document_id}/versions/{version_row['version']}"
            ),
            "@type": "DocumentVersion",
            "version": version_row["version"],
            "fileName": version_row["file_name"],
            "mimeType": version_row["mime_type"],
            "sizeBytes": version_row["size_bytes"],
            "author": version_row["author"],
            "createdDate": domain.iso(version_row.get("created_at")),
            "current": current,
        }
    )


def note_to_resource(note_row: dict[str, Any], base_path: str) -> dict[str, Any]:
    """The ``Note`` resource (contract › Note) — shared by the read handlers and
    the ``NoteCreateEvent`` body (one definition, no drift)."""
    resource_id = str(note_row["id"])
    return domain.without_none(
        {
            "id": resource_id,
            "href": f"{base_path}/note/{resource_id}",
            "@type": "Note",
            "text": note_row["text"],
            "author": note_row["author"],
            "createdAt": domain.iso(note_row.get("created_at")),
            "customerProjectId": str(note_row["customer_project_id"]),
            "siteId": str(note_row["site_id"]) if note_row.get("site_id") else None,
            "orderId": str(note_row["order_id"]) if note_row.get("order_id") else None,
        }
    )


def requirement_to_resource(row: dict[str, Any], base_path: str) -> dict[str, Any]:
    """The ``DocumentRequirement`` resource (contract › DocumentRequirement) —
    one required-document configuration row."""
    resource_id = str(row["id"])
    return domain.without_none(
        {
            "id": resource_id,
            "href": f"{base_path}/documentRequirement/{resource_id}",
            "@type": "DocumentRequirement",
            "productSpecificationRef": row["product_specification_ref"],
            "documentType": row["document_type"],
            "enabled": row["enabled"],
            "createdDate": domain.iso(row.get("created_at")),
        }
    )


def document_create_spec(
    *,
    header_row: dict[str, Any],
    version_row: dict[str, Any],
    base_path: str,
    order_id: str | None,
) -> EventSpec:
    """``DocumentCreateEvent`` — the **full** created ``document`` resource
    (contract › DocumentCreateEventBody). ``subject`` = the document id;
    ``orderid`` when order-tied (D8)."""
    return EventSpec(
        component=COMPONENT,
        event_type=DOCUMENT_CREATE,
        subject=str(header_row["id"]),
        event={"document": document_to_resource(header_row, version_row, base_path)},
        order_id=order_id,
    )


def document_version_create_spec(
    *, header_row: dict[str, Any], version: int, order_id: str | None
) -> EventSpec:
    """``DocumentVersionCreateEvent`` — names the document and the new version
    (plus the type and project for consumer routing; contract ›
    DocumentVersionCreateEventBody). ``subject`` = the document id."""
    event: dict[str, Any] = {
        "document": {
            "id": str(header_row["id"]),
            "version": version,
            "documentType": header_row["document_type"],
            "customerProjectId": str(header_row["customer_project_id"]),
        }
    }
    return EventSpec(
        component=COMPONENT,
        event_type=DOCUMENT_VERSION_CREATE,
        subject=str(header_row["id"]),
        event=event,
        order_id=order_id,
    )


def note_create_spec(
    *, note_row: dict[str, Any], base_path: str, order_id: str | None
) -> EventSpec:
    """``NoteCreateEvent`` — the **full** created ``note`` resource (contract ›
    NoteCreateEventBody). ``subject`` = the note id; ``orderid`` when
    order-targeted."""
    return EventSpec(
        component=COMPONENT,
        event_type=NOTE_CREATE,
        subject=str(note_row["id"]),
        event={"note": note_to_resource(note_row, base_path)},
        order_id=order_id,
    )


def note_delete_spec(*, note_id: str, order_id: str | None) -> EventSpec:
    """``NoteDeleteEvent`` — identifies the deleted note (contract ›
    NoteDeleteEventBody). ``subject`` = the note id; ``orderid`` when the
    deleted note was order-targeted."""
    return EventSpec(
        component=COMPONENT,
        event_type=NOTE_DELETE,
        subject=note_id,
        event={"note": {"id": note_id}},
        order_id=order_id,
    )


def write_document_change_event(
    conn: Executor,
    *,
    header_row: dict[str, Any],
    version: int,
    version_row: dict[str, Any] | None,
    base_path: str,
) -> OutboxRow:
    """Write the document outbox row **inside the caller's transaction** —
    ``DocumentCreateEvent`` when ``version == 1``, else
    ``DocumentVersionCreateEvent`` (exactly one per committed confirm; D8).
    ``orderid`` rides when the document is order-tied."""
    order_id = str(header_row["order_id"]) if header_row.get("order_id") else None
    if version == 1 and version_row is not None:
        spec = document_create_spec(
            header_row=header_row,
            version_row=version_row,
            base_path=base_path,
            order_id=order_id,
        )
    else:
        spec = document_version_create_spec(
            header_row=header_row, version=version, order_id=order_id
        )
    return _writer.write(conn, spec, correlation_id=_correlation_id())


def write_note_create_event(
    conn: Executor, *, note_row: dict[str, Any], base_path: str
) -> OutboxRow:
    """Write the ``NoteCreateEvent`` outbox row **inside the caller's
    transaction** (same connection as the note insert — D8)."""
    order_id = str(note_row["order_id"]) if note_row.get("order_id") else None
    return _writer.write(
        conn,
        note_create_spec(note_row=note_row, base_path=base_path, order_id=order_id),
        correlation_id=_correlation_id(),
    )


def write_note_delete_event(
    conn: Executor, *, note_id: str, order_id: str | None
) -> OutboxRow:
    """Write the ``NoteDeleteEvent`` outbox row **inside the caller's
    transaction** (same connection as the note delete — D8). ``orderid`` rides
    when the deleted note was order-targeted."""
    return _writer.write(
        conn,
        note_delete_spec(note_id=note_id, order_id=order_id),
        correlation_id=_correlation_id(),
    )
