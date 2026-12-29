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

from datetime import UTC, datetime
from typing import Any, Literal

from galaxy_common.tmf import TmfResource
from pydantic import BaseModel, ConfigDict, Field, field_validator

__all__ = [
    "CATEGORY_MAX_LEN",
    "DESCRIPTION_MAX_LEN",
    "DOCUMENT_DESCRIPTION_MAX_LEN",
    "DOCUMENT_NAME_MAX_LEN",
    "FILE_NAME_MAX_LEN",
    "FORECAST_OVERRIDE_REASON_MAX_LEN",
    "NOTE_TEXT_MAX_LEN",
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
    "DocumentContentDownload",
    "DocumentCreate",
    "DocumentRequirementCreate",
    "DocumentRequirementStatus",
    "DocumentRequirementStatusItem",
    "DocumentRequirementStatusSatisfiedBy",
    "DocumentUploadIntentCreate",
    "DocumentUploadIntentResult",
    "ForecastOverrideSet",
    "JeopardyMilestone",
    "JeopardySiteGroup",
    "JeopardySummary",
    "NoteCreate",
    "RolloutGroupCreate",
    "RolloutGroupManagerCommand",
    "RolloutGroupPatch",
    "RolloutGroupSiteCommand",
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
    "reject_control_characters",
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


#: The async command names (design › §4 — the three commands of this change;
#: add-project-hierarchy-model adds the nine rolloutGroup/release commands,
#: registered with the delivered generic command envelope in task 2.5).
CommandName = Literal[
    "createAppointment",
    "patchAppointment",
    "generateStatusReport",
    # add-project-hierarchy-model — rolloutGroup (task 2.1 / 2.5)
    "createRolloutGroup",
    "updateRolloutGroup",
    "assignRolloutGroupManager",
    "assignRolloutGroupSite",
    "removeRolloutGroupSite",
    # add-project-hierarchy-model — release (task 2.2 / 2.5)
    "createRelease",
    "addReleaseSite",
    "removeReleaseSite",
    "releaseRelease",
]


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


# --------------------------------------------------------------------------
# add-project-documents-and-notes — documents, notes and requirement config
# (design › Contracts / Data model; threat-model TM-2).
# --------------------------------------------------------------------------

#: The TM-2 boundary caps (threat-model TM-2 / task 3.2): the contract pins
#: ``maxLength`` on ``fileName`` (255), ``name`` (500) and ``description``
#: (2000); the note text cap (4000) mirrors the contract's ``NoteCreate.text``
#: and the DDL CHECK. C0/C1 control characters are rejected in ``fileName`` at
#: this boundary (the RFC 5987 encoding makes disposition injection safe, but
#: unbounded/control strings must not flow into DSQL, events or logs).
FILE_NAME_MAX_LEN = 255
DOCUMENT_NAME_MAX_LEN = 500
DOCUMENT_DESCRIPTION_MAX_LEN = 2000
NOTE_TEXT_MAX_LEN = 4000


def reject_control_characters(value: str) -> str:
    """Reject C0 (0x00–0x1F, 0x7F) and C1 (0x80–0x9F) control characters —
    the TM-2 boundary rule for ``fileName`` (task 3.2)."""
    if any(
        ord(char) < 32 or ord(char) == 127 or 128 <= ord(char) <= 159 for char in value
    ):
        raise ValueError("must not contain control characters")
    return value


class DocumentUploadIntentCreate(_ClosedModel):
    """The upload-intent payload (closed — contract ›
    ``DocumentUploadIntentCreate``). The **declared** MIME type and size are
    re-checked against the stored object at confirm (never trusted); the TM-2
    caps bound ``name``/``description``/``fileName`` and ``fileName`` rejects
    control characters at this boundary."""

    name: str = Field(min_length=1, max_length=DOCUMENT_NAME_MAX_LEN)
    documentType: str = Field(min_length=1)
    description: str | None = Field(
        default=None, max_length=DOCUMENT_DESCRIPTION_MAX_LEN
    )
    customerProjectId: str = Field(min_length=1)
    siteId: str | None = None
    orderId: str | None = None
    mimeType: str = Field(min_length=1)
    sizeBytes: int = Field(ge=0)
    fileName: str = Field(min_length=1, max_length=FILE_NAME_MAX_LEN)

    @field_validator("fileName")
    @classmethod
    def _file_name_no_controls(cls, value: str) -> str:
        return reject_control_characters(value)


class DocumentCreate(_ClosedModel):
    """The confirm payload (closed — contract › ``DocumentCreate``). Carries
    the intent's ``uploadId`` plus the document metadata; every field is
    re-validated server-side at confirm (scope belong-to, vocabulary, declared
    size/MIME against the S3-HEADed stored object)."""

    uploadId: str = Field(min_length=1)
    name: str = Field(min_length=1, max_length=DOCUMENT_NAME_MAX_LEN)
    documentType: str = Field(min_length=1)
    description: str | None = Field(
        default=None, max_length=DOCUMENT_DESCRIPTION_MAX_LEN
    )
    customerProjectId: str = Field(min_length=1)
    siteId: str | None = None
    orderId: str | None = None
    mimeType: str = Field(min_length=1)
    sizeBytes: int = Field(ge=0)
    fileName: str = Field(min_length=1, max_length=FILE_NAME_MAX_LEN)

    @field_validator("fileName")
    @classmethod
    def _file_name_no_controls(cls, value: str) -> str:
        return reject_control_characters(value)


class DocumentUploadIntentResult(_ClosedModel):
    """The upload offer (contract › ``DocumentUploadIntentResult``): a
    presigned PUT URL for the server-generated staging key, valid 15 minutes.
    The URL is a short-lived bearer credential for one unpublished staging
    object — it appears only in the response body, never in logs."""

    uploadId: str = Field(min_length=1)
    uploadUrl: str = Field(min_length=1)
    uploadMethod: Literal["PUT"] = "PUT"
    expiresAt: datetime


class DocumentContentDownload(_ClosedModel):
    """The download offer (contract › ``DocumentContentDownload``): a
    presigned GET URL valid 15 minutes for one version's content, carrying the
    stored file name and MIME type via response overrides. Generated only
    after the authorization decision; never logged."""

    documentId: str = Field(min_length=1)
    version: int = Field(ge=1)
    fileName: str = Field(min_length=1)
    mimeType: str = Field(min_length=1)
    downloadUrl: str = Field(min_length=1)
    expiresAt: datetime


class NoteCreate(_ClosedModel):
    """The note-create payload (closed — contract › ``NoteCreate``). There is
    **no author field** — the author is the authenticated caller (never
    caller-supplied). ``text`` is non-empty and capped at 4000 (the spec's
    "note text is required" scenario)."""

    text: str = Field(min_length=1, max_length=NOTE_TEXT_MAX_LEN)
    customerProjectId: str = Field(min_length=1)
    siteId: str | None = None
    orderId: str | None = None


class DocumentRequirementCreate(_ClosedModel):
    """The requirement-config payload (closed — contract ›
    ``DocumentRequirementCreate``). ``documentType`` is validated against the
    configured vocabulary at the handler; a duplicate (spec, type) pair is a
    409."""

    productSpecificationRef: str = Field(min_length=1)
    documentType: str = Field(min_length=1)
    enabled: bool = True


class DocumentRequirementStatusSatisfiedBy(_ClosedModel):
    """The one satisfying document of a required type (contract ›
    ``DocumentRequirementStatusItem.satisfiedBy``) — a deterministic pick
    (highest ``lastUpdated``, then id), or null when the type is missing."""

    documentId: str = Field(min_length=1)
    version: int = Field(ge=1)


class DocumentRequirementStatusItem(_ClosedModel):
    """One required type's satisfied/missing state (contract ›
    ``DocumentRequirementStatusItem``)."""

    documentType: str = Field(min_length=1)
    satisfied: bool
    satisfiedBy: DocumentRequirementStatusSatisfiedBy | None = None
    requiredByProductSpecifications: list[str] = Field(default_factory=list)


class DocumentRequirementStatus(_ClosedModel):
    """The **computed, read-only** required-document checklist status
    (contract › ``DocumentRequirementStatus``) — never stored, never an event,
    never a mutation of handoff-checklist behavior. Carries **no ``id``/
    ``href``** (a query result, not a stored resource — the jeopardySummary
    precedent). ``satisfied`` is vacuously true when no required types are
    configured."""

    customerProjectId: str = Field(min_length=1)
    siteId: str | None = None
    satisfied: bool
    checkedAt: datetime
    items: list[DocumentRequirementStatusItem] = Field(default_factory=list)


# --------------------------------------------------------------------------
# add-four-date-model — the PM forecast override command payload
# --------------------------------------------------------------------------

#: The override ``reason`` cap (contract › ``ForecastOverrideSet.reason``
#: ``maxLength: 500``).
FORECAST_OVERRIDE_REASON_MAX_LEN = 500


class ForecastOverrideSet(_ClosedModel):
    """The forecast-override command payload (closed — contract ›
    ``ForecastOverrideSet``): exactly ``{forecastDate, reason}``.

    ``forecastDate`` is a mandatory ISO date-time **with a timezone offset**: a
    bare date or a naive timestamp is refused with 400 (the four-date model's
    boundary rule), and an offset timestamp is normalised to its UTC instant.
    ``reason`` is mandatory: stripped non-empty, at most 500 characters and
    control characters rejected (C0/C1 — the untrusted free-text rule).

    There is **no** ``actor`` field: the actor is the verified caller, never
    the payload (threat-model S-4) — an ``actor`` key is an unknown key (400)."""

    forecastDate: datetime
    reason: str

    @field_validator("forecastDate", mode="before")
    @classmethod
    def _parse_forecast_date(cls, value: Any) -> datetime:
        if not isinstance(value, str):
            # A Pydantic before-validator must raise ValueError for a 400.
            raise ValueError(  # noqa: TRY004 — payload validation, never an internal type error
                "must be an ISO date-time string with a timezone offset"
            )
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            raise ValueError(
                "must be a valid ISO date-time with a timezone offset"
            ) from None
        if parsed.tzinfo is None:
            raise ValueError("must include a timezone offset (a bare date is refused)")
        return parsed.astimezone(UTC)

    @field_validator("reason", mode="before")
    @classmethod
    def _validate_reason(cls, value: Any) -> str:
        if not isinstance(value, str):
            # A Pydantic before-validator must raise ValueError for a 400.
            raise ValueError(  # noqa: TRY004 — payload validation, never an internal type error
                "must be a string"
            )
        reject_control_characters(value)
        stripped = value.strip()
        if not stripped:
            raise ValueError("must not be empty")
        if len(stripped) > FORECAST_OVERRIDE_REASON_MAX_LEN:
            raise ValueError(
                f"must be at most {FORECAST_OVERRIDE_REASON_MAX_LEN} characters"
            )
        return stripped


# --------------------------------------------------------------------------
# add-project-hierarchy-model — rollout-group command bodies (task 2.1;
# design › Contracts / Handlers and modules; threat-model T1/E1/I1).
#
# Every payload is **closed** (``extra="forbid"`` — mass assignment is a
# 400). The empty/whitespace-only name rule is enforced here at the boundary
# (the DDL CHECK ``length(btrim(name)) > 0`` is the second line of defence),
# so both the REST body and the async command payload (task 2.5) reject a
# blank name with a 400 and nothing is created (review-focus item 2).
# --------------------------------------------------------------------------


def _non_blank(value: str | None) -> str | None:
    """Reject an empty or whitespace-only string (``None`` passes through —
    the optional-field case is the caller's concern)."""
    if value is not None and not value.strip():
        raise ValueError("must not be blank")
    return value


class RolloutGroupCreate(_ClosedModel):
    """The create payload (closed — contract › ``RolloutGroupCreate``,
    ``additionalProperties: false`` against ``{customerProjectId, name}``)."""

    customerProjectId: str = Field(min_length=1)
    name: str = Field(min_length=1)

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value


class RolloutGroupPatch(_ClosedModel):
    """The merge-patch payload (closed — contract › ``RolloutGroupPatch``,
    closed against ``{name}``). Any other key — notably the non-patchable
    ``customerProjectId``, ``customerExternalId``, ``ownProjectManagerUserId``
    and ``memberSites`` — is rejected with a 400. ``model_fields_set``
    distinguishes an absent ``name`` from an explicit ``null`` (RC-1)."""

    name: str | None = Field(default=None, min_length=1)

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value: str | None) -> str | None:
        return _non_blank(value)


class RolloutGroupManagerCommand(_ClosedModel):
    """The assignManager payload (closed — contract ›
    ``RolloutGroupManagerCommand`` against ``{userId}``). ``userId: null``
    clears the own PM (the group is then governed by the project's PM)."""

    userId: str | None

    @field_validator("userId")
    @classmethod
    def _user_id_not_blank(cls, value: str | None) -> str | None:
        return _non_blank(value)


class RolloutGroupSiteCommand(_ClosedModel):
    """The assignSite / removeSite payload (closed — contract ›
    ``RolloutGroupSiteCommand`` against ``{siteId}``)."""

    siteId: str = Field(min_length=1)
