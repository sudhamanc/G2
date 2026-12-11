"""Closed Pydantic boundary models for the appointment and status-report
resources (task 1.3 — design › §1 Contracts; threat model R3/R7/R11).

Every model here is **closed** (``extra="forbid"``): an unknown key is a 400,
never silently dropped (R3 — mass assignment). The create/patch payloads are
closed against exactly the sets the contract declares:

- ``AppointmentCreate`` — ``{customerProjectId, siteId, category, description,
  validFor, relatedParty, relatedPlace, relatedEntity}``. **``status`` is not
  settable** — an appointment is always created ``initialized``;
  ``customerProjectId``/``siteId`` are the scoping keys and are **not patchable**
  (they exist on the read model and the create payload only).
- ``AppointmentPatch`` — ``{category, description, validFor, relatedParty,
  relatedPlace, relatedEntity, status}`` (design › §1 patchable set). A
  non-patchable key (``customerProjectId``, ``siteId``, ``created_by``, …) is
  rejected here with a 400 naming the key.

**String-length caps (R7/R11).** The contract deliberately declares **no**
``maxLength`` on the free-text fields (task 1.1 confirmed); the caps are a
code obligation — the PDF renderer (task 3.3, plain-text APIs only) and the
jsonb storage are bounded by these values, not by the contract:

- ``description`` — 2000 chars;
- ``category`` — 128 chars;
- participant ``name`` — 200 chars; participant ``role`` — 128 chars;
- place ``name`` — 200 chars.

``AppointmentRelatedEntity`` is the contract's **opaque** reference ("stored
as-is; never filtered on") — it carries no cap by design.

**Headers (m-0139 lesson).** ``Idempotency-Key`` and ``correlationId`` carry
**no** ``maxLength`` anywhere (the gateway hashes the key; the handler
substitutes a malformed correlation id) — only ``min_length=1``.

The async command envelope (design › §4, D6) is closed as well; its
``payload`` is validated per command by the **same** closed REST body models
(``AppointmentCreate`` / ``AppointmentPatch`` / ``StatusReportCreate``) the
router uses — one domain service, one result (task 6.1).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from galaxy_common.tmf import TmfResource
from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "CATEGORY_MAX_LEN",
    "DESCRIPTION_MAX_LEN",
    "PARTICIPANT_NAME_MAX_LEN",
    "PARTICIPANT_ROLE_MAX_LEN",
    "PLACE_NAME_MAX_LEN",
    "Appointment",
    "AppointmentCreate",
    "AppointmentParticipant",
    "AppointmentPatch",
    "AppointmentPlace",
    "AppointmentRelatedEntity",
    "AppointmentStatus",
    "AppointmentTransition",
    "CommandEnvelope",
    "CommandName",
    "CommandPrincipal",
    "JeopardyMilestone",
    "JeopardySiteGroup",
    "JeopardySummary",
    "SnapshotMilestone",
    "SnapshotProject",
    "SnapshotRaItem",
    "SnapshotSite",
    "SnapshotUpcomingAppointment",
    "StatusReport",
    "StatusReportCreate",
    "StatusReportExportResult",
    "StatusReportSnapshot",
    "TimePeriod",
]

#: The string-length caps (R7/R11 — the contract declares none; see the module
#: docstring). The PDF renderer and the jsonb storage rely on these bounds.
DESCRIPTION_MAX_LEN = 2000
CATEGORY_MAX_LEN = 128
PARTICIPANT_NAME_MAX_LEN = 200
PARTICIPANT_ROLE_MAX_LEN = 128
PLACE_NAME_MAX_LEN = 200

#: The TMF646 lifecycle statuses (contract › Appointment.status).
AppointmentStatus = Literal[
    "initialized", "confirmed", "cancelled", "completed", "failed"
]


class _ClosedModel(BaseModel):
    """Closed (``extra="forbid"``) base for the non-resource models."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class TimePeriod(_ClosedModel):
    """The TMF630 ``TimePeriod`` (contract › TimePeriod) — the appointment's
    required time window. ``end`` after ``start`` is the domain rule (task 3.1,
    validated inside the transaction); the boundary only types the values."""

    start: datetime
    end: datetime


class AppointmentParticipant(_ClosedModel):
    """A participant of an appointment (contract › AppointmentParticipant).
    ``name`` is a display string, never a secret (design › Security)."""

    id: str = Field(min_length=1)
    role: str = Field(min_length=1, max_length=PARTICIPANT_ROLE_MAX_LEN)
    name: str | None = Field(default=None, max_length=PARTICIPANT_NAME_MAX_LEN)


class AppointmentPlace(_ClosedModel):
    """The place of an appointment (contract › AppointmentPlace)."""

    id: str | None = Field(default=None, min_length=1)
    name: str | None = Field(default=None, max_length=PLACE_NAME_MAX_LEN)


class AppointmentRelatedEntity(_ClosedModel):
    """An opaque related entity (contract › AppointmentRelatedEntity) — stored
    as-is, never filtered on; deliberately uncapped (opaque reference)."""

    id: str | None = None
    type: str | None = None
    name: str | None = None


class AppointmentTransition(_ClosedModel):
    """A recorded status transition — the contract's ``RaTransition`` shape
    (reused unchanged, design › §1). Built **server-side** from the
    authenticated principal (task 3.1); never accepted from a payload."""

    from_status: str | None = Field(default=None, alias="from")
    to: str = Field(min_length=1)
    at: datetime
    by: str = Field(min_length=1)


class Appointment(TmfResource):
    """The appointment resource (TMF646 v4 shape — contract › Appointment).

    ``customerProjectId`` (required) and ``siteId`` (nullable) are the
    scoping keys: ``readOnly`` in the contract and **absent from
    ``AppointmentPatch``** (R3). ``status`` is the TMF646 lifecycle state."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    type: Literal["Appointment"] = Field(default="Appointment", alias="@type")
    customerProjectId: str = Field(min_length=1)
    siteId: str | None = None
    category: str | None = Field(default=None, max_length=CATEGORY_MAX_LEN)
    description: str | None = Field(default=None, max_length=DESCRIPTION_MAX_LEN)
    status: AppointmentStatus
    validFor: TimePeriod
    relatedParty: list[AppointmentParticipant] = Field(default_factory=list)
    relatedPlace: AppointmentPlace | None = None
    relatedEntity: list[AppointmentRelatedEntity] = Field(default_factory=list)
    transitions: list[AppointmentTransition] = Field(default_factory=list)
    createdDate: datetime | None = None
    lastUpdated: datetime | None = None


class AppointmentCreate(_ClosedModel):
    """The create payload (closed — contract › AppointmentCreate).

    **``status`` is not settable** (an appointment is always created
    ``initialized``); ``customerProjectId``/``siteId`` are accepted here only —
    they are non-patchable (R3)."""

    customerProjectId: str = Field(min_length=1)
    siteId: str | None = None
    category: str | None = Field(default=None, max_length=CATEGORY_MAX_LEN)
    description: str | None = Field(default=None, max_length=DESCRIPTION_MAX_LEN)
    validFor: TimePeriod
    relatedParty: list[AppointmentParticipant] = Field(default_factory=list)
    relatedPlace: AppointmentPlace | None = None
    relatedEntity: list[AppointmentRelatedEntity] = Field(default_factory=list)


class AppointmentPatch(_ClosedModel):
    """The merge-patch payload (closed — contract › AppointmentPatch; the
    patchable set is pinned: ``category``/``description``/``validFor``/
    ``relatedParty``/``relatedPlace``/``relatedEntity``/``status``).

    ``customerProjectId``/``siteId`` are **not** patchable (R3 — an attempt is
    a 400 naming the key). ``validFor``/``relatedPlace``/``relatedParty`` are
    the **reschedule** fields: accepted only while ``initialized`` (ADR-0018 —
    the state-machine gate is task 3.1, inside the transaction). A field's
    explicit ``null`` vs absence is the handler's concern (the RC-1 pattern,
    task 4.3) — ``model_fields_set`` distinguishes them."""

    category: str | None = Field(default=None, max_length=CATEGORY_MAX_LEN)
    description: str | None = Field(default=None, max_length=DESCRIPTION_MAX_LEN)
    validFor: TimePeriod | None = None
    relatedParty: list[AppointmentParticipant] | None = None
    relatedPlace: AppointmentPlace | None = None
    relatedEntity: list[AppointmentRelatedEntity] | None = None
    status: AppointmentStatus | None = None


class JeopardyMilestone(_ClosedModel):
    """A milestone in jeopardy, with its reason (contract › JeopardyMilestone)."""

    id: str = Field(min_length=1)
    name: str | None = None
    jeopardyReason: str = Field(min_length=1)
    dueDate: datetime | None = None


class JeopardySiteGroup(_ClosedModel):
    """The milestones in jeopardy at one site (contract › JeopardySiteGroup).
    An order spanning several sites lists its milestone under each covered
    site (D4)."""

    siteId: str = Field(min_length=1)
    siteCode: str = Field(min_length=1)
    siteName: str | None = None
    milestones: list[JeopardyMilestone] = Field(default_factory=list)


class JeopardySummary(_ClosedModel):
    """The project-level jeopardy roll-up (contract › JeopardySummary) — a
    read-time aggregation (D4); entries clear when the milestone's jeopardy
    clears."""

    customerProjectId: str = Field(min_length=1)
    bySite: list[JeopardySiteGroup] = Field(default_factory=list)


class SnapshotProject(_ClosedModel):
    """The report snapshot's project section (contract › StatusReportSnapshot)."""

    id: str | None = None
    name: str | None = None
    state: Literal["active", "closed"] | None = None


class SnapshotSite(_ClosedModel):
    """The report snapshot's per-site progress section."""

    id: str | None = None
    siteCode: str | None = None
    siteName: str | None = None
    rolledUpStatus: str | None = None


class SnapshotMilestone(_ClosedModel):
    """The report snapshot's milestone section."""

    id: str | None = None
    name: str | None = None
    dueDate: datetime | None = None
    state: Literal["pending", "achieved"] | None = None
    jeopardy: bool | None = None
    jeopardyReason: str | None = None


class SnapshotRaItem(_ClosedModel):
    """The report snapshot's open-RAID section."""

    id: str | None = None
    raType: Literal["risk", "assumption", "issue", "dependency"] | None = None
    title: str | None = None
    owner: str | None = None
    status: Literal["open", "inProgress"] | None = None
    dueDate: datetime | None = None


class SnapshotUpcomingAppointment(_ClosedModel):
    """The report snapshot's upcoming-appointment section (non-terminal,
    window not yet ended, ordered by window start)."""

    id: str | None = None
    siteId: str | None = None
    category: str | None = Field(default=None, max_length=CATEGORY_MAX_LEN)
    status: Literal["initialized", "confirmed"] | None = None
    validFor: TimePeriod | None = None


class StatusReportSnapshot(_ClosedModel):
    """The immutable report body (contract › StatusReportSnapshot) — the typed
    read model the Portal (#22–23) and the future project-status agent (#13)
    consume. Assembled by task 3.2 from the live projections."""

    project: SnapshotProject | None = None
    sites: list[SnapshotSite] = Field(default_factory=list)
    milestones: list[SnapshotMilestone] = Field(default_factory=list)
    jeopardySummary: JeopardySummary | None = None
    openRaItems: list[SnapshotRaItem] = Field(default_factory=list)
    upcomingAppointments: list[SnapshotUpcomingAppointment] = Field(
        default_factory=list
    )


class StatusReport(TmfResource):
    """A recorded status-report instance (contract › StatusReport) — an
    immutable snapshot; regenerating produces a new instance, never a mutation
    (D5)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    type: Literal["StatusReport"] = Field(default="StatusReport", alias="@type")
    customerProjectId: str = Field(min_length=1)
    generatedAt: datetime
    snapshot: StatusReportSnapshot


class StatusReportCreate(_ClosedModel):
    """The generate payload (closed — contract › StatusReportCreate)."""

    customerProjectId: str = Field(min_length=1)


class StatusReportExportResult(_ClosedModel):
    """The export offer (contract › StatusReportExportResult): a presigned GET
    URL for the rendered PDF, valid 15 minutes (single object). The URL is a
    bearer credential — it appears only in the response body, never in logs
    (R5)."""

    reportId: str = Field(min_length=1)
    format: Literal["application/pdf"] = "application/pdf"
    downloadUrl: str = Field(min_length=1)
    expiresAt: datetime


#: The async command names (design › §4 — the three commands of this change).
CommandName = Literal["createAppointment", "patchAppointment", "generateStatusReport"]


class CommandPrincipal(_ClosedModel):
    """The acting principal asserted by a **trusted producer** (R1 — the trust
    invariant: the envelope ``principal`` is an assertion by a trusted
    producer; producer write access is restricted in CDK, task 7.1; the
    consumer fails closed on an absent/malformed principal, task 6.1)."""

    sub: str = Field(min_length=1)
    roles: list[str] = Field(default_factory=list)


class CommandEnvelope(_ClosedModel):
    """The async command envelope (design › §4, D6) — closed.

    ``payload`` is validated per command by the **same** closed REST body
    models the router uses (``AppointmentCreate`` / ``AppointmentPatch`` /
    ``StatusReportCreate``) — one domain service, one result. ``idempotencyKey``
    and ``correlationId`` carry **no** ``maxLength`` (m-0139 lesson — the
    gateway hashes the key; the handler substitutes a malformed correlation
    id)."""

    command: CommandName
    payload: dict[str, Any]
    idempotencyKey: str = Field(min_length=1)
    correlationId: str | None = Field(default=None, min_length=1)
    principal: CommandPrincipal
