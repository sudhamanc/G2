# `services/project-management` — the project-management component (customer-project core)

The Galaxy **customer-project core** (change `add-project-management-core`,
roadmap change 6 of the full-platform roadmap, extended by change
`add-project-reporting-and-appointments`, roadmap change 7, and change
`add-appointment-flowback`): a TMF630-conformant **`customerProject`**
resource — a Galaxy-custom resource grouping a customer's orders, sites,
milestones, RAID items, tasks, **appointments (TMF646)** and **status
reports** — fed **automatically by product-ordering events**. An accepted
order (TMF622) creates or joins the customer's project, registers the order's
sites from its `place[]` and derives a milestone from its requested
completion date; order state changes move the per-site roll-up and the
milestone; the PM raises risks and tasks against a project or a site, books
site-visit appointments and generates exportable status reports; every read
and write is scoped to the caller's assigned customers through the platform
policy service. The `galaxy.project-management.*` events are the live-update
feed the Project Portal (roadmap #20–23) builds on.

`add-appointment-flowback` adds the **flowback leg** (ADR-0031): appointments
scheduled in an **external fulfillment tool** flow back as hub events into the
**same** appointment view — one record per external appointment with source
attribution, a forward-only lifecycle policy, rejection-and-audit paths and
exactly-once announcements, **without re-entry** (see
[Appointment flowback](#appointment-flowback-add-appointment-flowback)).

`add-project-documents-and-notes` adds the **document** resource (TMF667-shaped:
typed, versioned, scoped to a project / site / order, two-step presigned S3
upload), the **required-document** configuration + computed checklist status,
and the generic **note** resource (see
[Documents, notes and required documents](#documents-notes-and-required-documents-add-project-documents-and-notes)).

`add-four-date-model` adds the **four-date model** to site services and
milestones — `requestedDate`, `committedDate`, `forecastDate` and `actualDate`,
the SLA basis with its source, the derived status with its milestone filter,
the PM forecast-override commands, a scheduled evaluator Lambda, a second
`component=orchestration` hub registration and `SiteStateChangeEvent` — see
[The four-date model, SLA basis and derived status](#the-four-date-model-sla-basis-and-derived-status-add-four-date-model).

`add-project-hierarchy-model` adds the **release-driven hierarchy**:
**rollout groups** (sub-projects with their own project manager), **releases**
(execution batches within a group), the **site release lifecycle state** with
the derived **change path**, the internal M2M **releaseView** read, and five
new events (see
[Release-driven hierarchy](#release-driven-hierarchy-add-project-hierarchy-model)).

This component is **five plain event-driven Lambdas** — an API router, an SQS
event-source consumer for the order-feed + orchestration projections (two
queues on one function), an SQS command consumer for the async command entry,
an SQS flowback consumer for the hub-sourced appointment events
(`add-appointment-flowback`), and a scheduled derived-date evaluator
(`add-four-date-model`, EventBridge Scheduler rate 5 min) — plus the shared
event-hub outbox sweeper; no durable executions, no callbacks. It **references
but does not own** customer data (party-account), order data
(product-ordering) and the PM-to-customer assignments (identity-access).

Contracts: [`contracts/openapi/project-management.yaml`](../../contracts/openapi/project-management.yaml)
1.5.0 (the API) and [`contracts/asyncapi/project-management.yaml`](../../contracts/asyncapi/project-management.yaml)
1.3.0 (the twenty event types + the consumed channels). Spec deltas:
[`openspec/changes/archive/2026-12-10-add-project-management-core/specs/project-management/spec.md`](../../openspec/changes/archive/2026-12-10-add-project-management-core/specs/project-management/spec.md)
and
[`openspec/changes/archive/2026-12-11-add-project-reporting-and-appointments/specs/project-management/spec.md`](../../openspec/changes/archive/2026-12-11-add-project-reporting-and-appointments/specs/project-management/spec.md)
and
[`openspec/changes/archive/2026-12-29-add-project-hierarchy-model/specs/project-management/spec.md`](../../openspec/changes/archive/2026-12-29-add-project-hierarchy-model/specs/project-management/spec.md)
and
[`openspec/changes/archive/2026-12-28-add-four-date-model/specs/project-management/spec.md`](../../openspec/changes/archive/2026-12-28-add-four-date-model/specs/project-management/spec.md).
Designs: [`openspec/changes/archive/2026-12-10-add-project-management-core/design.md`](../../openspec/changes/archive/2026-12-10-add-project-management-core/design.md)
and [`openspec/changes/archive/2026-12-11-add-project-reporting-and-appointments/design.md`](../../openspec/changes/archive/2026-12-11-add-project-reporting-and-appointments/design.md)
and [`openspec/changes/archive/2026-12-29-add-project-hierarchy-model/design.md`](../../openspec/changes/archive/2026-12-29-add-project-hierarchy-model/design.md)
and [`openspec/changes/archive/2026-12-28-add-four-date-model/design.md`](../../openspec/changes/archive/2026-12-28-add-four-date-model/design.md).

## Resources — the 57-operation API surface

Five resources plus the appointment, status-report, document, note,
requirement, rollout-group and release resources under
`/tmf-api/projectManagement/v5`, dispatched by the
single Lambda entry point `project_management.router.handler` (an unknown route
gets a TMF-shaped 404). The 57 operations are those documented by the tables
below (the changes enumerated in this README); the integrated contract 1.5.0
additionally carries the `add-pm-assignment-and-checklists` operations
(assignment, checklists, acceptance, follow-ups, transfers), which that change
documents. **`customerProject` is a Galaxy-custom TMF630 resource**
(design D1 — there is no published TMF schema for a customer project; TMF701
process-flow and TMF697 work-order shapes are referenced for the task view, but
the resource follows the TMF630 conventions). **`appointment` is the published
TMF646 v4 resource** (change #7); **`document` is shaped on the published TMF667
v4 resource** (`add-project-documents-and-notes`); `statusReport` and `note` are
Galaxy-custom resources.

| Operation | Method + path | Idempotency-Key | AuthZ |
|---|---|---|---|
| `listCustomerProject` | `GET /customerProject` (`offset`/`limit`, `fields=`, filters `customerExternalId`/`state`; `X-Total-Count`/`X-Result-Count`) | n/a (read) | `readProjectData` (collection) + PM row-filter |
| `getCustomerProject` | `GET /customerProject/{id}` | n/a (read) | `readProjectData` per item |
| `createCustomerProject` | `POST /customerProject` (manual source; closed payload `{customerExternalId, name, description}`) | **required** | `manageProjectData` |
| `patchCustomerProject` | `PATCH /customerProject/{id}` (merge-patch; patchable `name`/`description`/`state`) | **required** | `manageProjectData` |
| `listProjectSite` | `GET /projectSite` (filter `customerProjectId`) | n/a (read) | `readProjectData` (collection) + PM row-filter |
| `getProjectSite` | `GET /projectSite/{id}` | n/a (read) | `readProjectData` per item |
| `listMilestone` | `GET /milestone` (filters `customerProjectId`/`state`/`jeopardy`/`derivedStatus`; `derivedStatus` is a closed enum) | n/a (read) | `readProjectData` (collection) + PM row-filter |
| `getMilestone` | `GET /milestone/{id}` | n/a (read) | `readProjectData` per item |
| `listRaItem` | `GET /raItem` (filters `customerProjectId`/`raType`/`status`/`siteId`) | n/a (read) | `readProjectData` (collection) + PM row-filter |
| `getRaItem` | `GET /raItem/{id}` | n/a (read) | `readProjectData` per item |
| `createRaItem` | `POST /raItem` (closed payload; `raType` ∈ `risk`/`assumption`/`issue`/`dependency`) | **required** | `manageProjectData` |
| `patchRaItem` | `PATCH /raItem/{id}` (merge-patch; patchable `title`/`description`/`owner`/`dueDate`/`status`) | **required** | `manageProjectData` |
| `listProjectTask` | `GET /projectTask` (filters `customerProjectId`/`status`/`siteId`/`owner`) | n/a (read) | `readProjectData` (collection) + PM row-filter |
| `getProjectTask` | `GET /projectTask/{id}` | n/a (read) | `readProjectData` per item |
| `createProjectTask` | `POST /projectTask` (closed payload) | **required** | `manageProjectData` |
| `patchProjectTask` | `PATCH /projectTask/{id}` (merge-patch; patchable `title`/`description`/`owner`/`dueDate`/`status`) | **required** | `manageProjectData` |

The nine operations added by change #7 (`add-project-reporting-and-appointments`):

| Operation | Method + path | Idempotency-Key | AuthZ |
|---|---|---|---|
| `listAppointment` | `GET /appointment` (`offset`/`limit`, `fields=`, filters `customerProjectId`/`siteId`/`status`; `X-Total-Count`/`X-Result-Count`) | n/a (read) | `readProjectData` (collection) + PM row-filter |
| `getAppointment` | `GET /appointment/{id}` | n/a (read) | `readProjectData` per item |
| `createAppointment` | `POST /appointment` (closed payload; `status` **not** settable — always created `initialized`) | **required** | `manageProjectData` |
| `patchAppointment` | `PATCH /appointment/{id}` (merge-patch; patchable `category`/`description`/`validFor`/`relatedParty`/`relatedPlace`/`relatedEntity`/`status`; **externally sourced records → 409** — see [Appointment flowback](#appointment-flowback-add-appointment-flowback)) | **required** | `manageProjectData` |
| `getJeopardySummary` | `GET /customerProject/{id}/jeopardySummary` (read-time roll-up — not a resource) | n/a (read) | `readProjectData` per item |
| `listStatusReport` | `GET /statusReport` (filter `customerProjectId`, newest first) | n/a (read) | `readProjectData` (collection) + PM row-filter |
| `generateStatusReport` | `POST /statusReport` (closed payload `{customerProjectId}`) | **required** | `readProjectData` per item |
| `getStatusReport` | `GET /statusReport/{id}` | n/a (read) | `readProjectData` per item |
| `exportStatusReport` | `POST /statusReport/{id}/export` (effect-free re-export — re-renders the same stored snapshot) | n/a | `readProjectData` per item |

The operation added by `add-entity-audit-trail`:

| Operation | Method + path | Idempotency-Key | AuthZ |
|---|---|---|---|
| `listAuditRecord` | `GET /auditRecord` (**Galaxy extension** — read-only audit trail of sites, tasks and RAID items; write methods → TMF-shaped 405) | n/a (read) | `readProjectData` (collection) + ICA-09 scoping — see [Entity audit trail](#entity-audit-trail-add-entity-audit-trail) |

The seventeen operations added by `add-project-documents-and-notes`:

| Operation | Method + path | Idempotency-Key | AuthZ |
|---|---|---|---|
| `createDocumentUploadIntent` | `POST /document/uploadIntent` (the **intent** leg — literal segment registered before `/document/{id}`) | **required** (a failed intent does not consume the key) | `manageProjectData` per item, **before any presign** |
| `createDocument` | `POST /document` (the **confirm** leg — re-validates everything against the S3-`HEAD`ed stored object) | **required** | `manageProjectData` per item |
| `listDocument` | `GET /document` (filters `customerProjectId`/`siteId`/`orderId`/`documentType`; `offset`/`limit` + `X-Total-Count`/`X-Result-Count`, `fields=`) | n/a (read) | `readProjectData` (collection) + PM row-filter |
| `getDocument` | `GET /document/{id}` (current-version metadata) | n/a (read) | `readProjectData` per item |
| `listDocumentVersion` | `GET /document/{id}/versions` (oldest first, `current` flagged) | n/a (read) | `readProjectData` per item |
| `getDocumentVersion` | `GET /document/{id}/versions/{version}` (immutable metadata) | n/a (read) | `readProjectData` per item |
| `getDocumentContent` | `POST /document/{id}/content` (`version` query optional — current when absent; offers a 15-min presigned GET) | n/a | `readProjectData` per item, **then** presign |
| `listDocumentType` | `GET /documentType` (the listable vocabulary — known set + configured custom types) | n/a (read) | any authenticated caller |
| `getDocumentUploadPolicy` | `GET /documentUploadPolicy` (restriction metadata for portal pre-checks — canonical enforcement stays server-side) | n/a (read) | any authenticated caller |
| `listDocumentRequirement` | `GET /documentRequirement` (filters `productSpecificationRef`/`documentType`) | n/a (read) | **unrestricted admin only** |
| `createDocumentRequirement` | `POST /documentRequirement` (closed payload; duplicate (spec, type) → 409 `StateConflict`) | **required** | **unrestricted admin only** |
| `deleteDocumentRequirement` | `DELETE /documentRequirement/{id}` (unknown id → 404) | n/a | **unrestricted admin only** |
| `getDocumentRequirementStatus` | `GET /documentRequirementStatus?customerProjectId[&siteId]` (computed, read-only — **no `id`/`href`**) | n/a (read) | `readProjectData` per item |
| `createNote` | `POST /note` (closed payload; author = the verified JWT `sub`, never client input) | **required** | `manageProjectData` per item |
| `listNote` | `GET /note` (filters `customerProjectId`/`siteId`/`orderId`; newest first) | n/a (read) | `readProjectData` (collection) + PM row-filter |
| `getNote` | `GET /note/{id}` | n/a (read) | `readProjectData` per item |
| `deleteNote` | `DELETE /note/{id}` (keyless — a repeated delete of a gone note is an honest 404) | n/a | `manageProjectData` per item, **then** the in-domain author-or-admin check |

The four operations added by `add-four-date-model` (contract 1.5.0 — Galaxy
extension commands on a site service or milestone; see
[The four-date model](#the-four-date-model-sla-basis-and-derived-status-add-four-date-model)):

| Operation | Method + path | Idempotency-Key | AuthZ |
|---|---|---|---|
| `setMilestoneForecastOverride` | `PUT /milestone/{id}/forecastOverride` (closed `ForecastOverrideSet` `{forecastDate, reason}`; 200 → the updated milestone) | **required** | `manageProjectData` per item (assigned-customer context) |
| `clearMilestoneForecastOverride` | `DELETE /milestone/{id}/forecastOverride` (200 → the updated milestone, computed forecast restored) | **required** | `manageProjectData` per item |
| `setSiteServiceForecastOverride` | `PUT /siteService/{id}/forecastOverride` (200 → the updated site service) | **required** | `manageProjectData` per item |
| `clearSiteServiceForecastOverride` | `DELETE /siteService/{id}/forecastOverride` (200 → the updated site service) | **required** | `manageProjectData` per item |

The fourteen operations added by `add-project-hierarchy-model` (the
release-driven hierarchy — see
[Release-driven hierarchy](#release-driven-hierarchy-add-project-hierarchy-model)):

| Operation | Method + path | Idempotency-Key | AuthZ |
|---|---|---|---|
| `listRolloutGroup` | `GET /rolloutGroup` (`offset`/`limit`, `fields=`, filters `customerProjectId`; `X-Total-Count`/`X-Result-Count`) | n/a (read) | `readProjectData` (collection) + PM row-filter |
| `createRolloutGroup` | `POST /rolloutGroup` (closed payload `RolloutGroupCreate`; empty/missing/whitespace-only name → 400, no group created) | **required** | `manageRolloutGroup` (fail closed) |
| `getRolloutGroup` | `GET /rolloutGroup/{id}` | n/a (read) | `readProjectData` per item |
| `updateRolloutGroup` | `PATCH /rolloutGroup/{id}` (merge-patch; closed against `{name}` — rename) | **required** | `manageRolloutGroup` |
| `assignRolloutGroupManager` | `POST /rolloutGroup/{id}/assignManager` (closed body `RolloutGroupManagerCommand`; the own PM must be an active project manager assigned to the project's customer, else 400) | **required** | `manageRolloutGroup` |
| `assignRolloutGroupSite` | `POST /rolloutGroup/{id}/assignSite` (closed body `RolloutGroupSiteCommand`; a site is in at most one group — re-assign → 400 naming the site) | **required** | `manageRolloutGroup` |
| `removeRolloutGroupSite` | `POST /rolloutGroup/{id}/removeSite` (a **released** site cannot be removed → 409 `SiteReleased`) | **required** | `manageRolloutGroup` |
| `listRelease` | `GET /release` (`offset`/`limit`, `fields=`, filters `customerProjectId`/`rolloutGroupId`/`state`; `X-Total-Count`/`X-Result-Count`) | n/a (read) | `readProjectData` (collection) + PM row-filter |
| `createRelease` | `POST /release` (closed body `ReleaseCreate`; empty release → 400; created `pending`) | **required** | `manageRelease` (fail closed) |
| `getRelease` | `GET /release/{id}` | n/a (read) | `readProjectData` per item |
| `addReleaseSite` | `POST /release/{id}/addSite` (closed body `ReleaseSiteCommand`; membership only while `pending` — a released release → 409; a site of another group or already in a release → 400) | **required** | `manageRelease` |
| `removeReleaseSite` | `POST /release/{id}/removeSite` (membership only while `pending`) | **required** | `manageRelease` |
| `releaseRelease` | `POST /release/{id}/release` — the atomic release (one DSQL transaction, OCC retry): every site `unreleased → released`; an already-released release under a new key → 409 `ReleaseAlreadyReleased`; a batch holding an already-`released` site → 409 `SiteAlreadyReleased` naming the site and its state (release stays `pending`, no site changes, no event) | **required** | `manageRelease` |
| `getProjectReleaseView` | `GET /customerProject/{id}/releaseView` — the **internal M2M read** (Cedar `readProjectReleaseView`, bound to `sourceComponent == "product-ordering"`; bounded read model; **never part of the PM user REST surface** — a user token is denied). A project with no groups/releases/sites returns **200 with empty collections, never 404** (a 404 is reserved for a named project/site that does not exist) | n/a (read) | `readProjectReleaseView` (M2M-only) |

The extended `projectSite` reads (delivered operations, extended by this
change): `listProjectSite` / `getProjectSite` now derive **`releaseState`**
(`unreleased | released`), **`changePath`** (`inPlace | inFlightChange |
changeOrder` — **derived, read-only, never stored**, ADR-0046) and **`releaseId`**
(nullable, read-only, derived from the membership table) at read time, and the
site list gains the filters `releaseState`, `rolloutGroupId` and `releaseId`
(with `X-Total-Count`/`X-Result-Count`). Per-site services and the rolled-up
fulfillment status come from the site's **released execution orders only** —
umbrella-order items never appear and never contribute.

**Umbrella milestones and the four dates.** An umbrella order's milestone takes
its forecast and actual dates from its child orders' items (each child's own
acceptance date and lead time, override first), and until the first child order
exists it uses the umbrella order's own lead time. The child facts are carried
over whenever a child order is accepted, changes state or dates, or records an
item completion. A project manager's forecast override on a child item reaches
the umbrella milestone with the child order's next event.

TMF630 conventions throughout: `id`/`href`/`@type` identity fields,
`offset`/`limit` paging with `X-Total-Count`/`X-Result-Count`, `fields=`
selection against a per-resource allow-list (unknown attribute → 400),
`application/merge-patch+json`, the TMF `Error` schema on every failure, and
`X-Correlation-Id` (a substitution rule — a malformed value is replaced, never
rejected). The nine command payloads are **closed**
(`additionalProperties: false` — an unknown or non-patchable key
(`id`/`customerExternalId`/`externalId`/`source`/`customerProjectId`/`siteId`
depending on the resource) is rejected with a TMF 400 naming it). Commands
require `Idempotency-Key` (missing → 400 `MissingIdempotencyKey`; a replay
returns the original status + body; a failed command does not consume its key).

Resource states: `customerProject` `active | closed`; `milestone`
`pending | achieved` (plus a `jeopardy` flag + reason); `raItem`
`open → inProgress → closed`; `projectTask` `open → inProgress → completed`;
`appointment` — the TMF646 lifecycle (below) — the terminal statuses reject any
further transition with a TMF `409` (`StateConflict`, resource unchanged).
Every RAID/task/appointment transition appends a server-side
`{from, to, at, by}` entry to the row's `transitions` log — the actor is built
from the authenticated principal, never accepted from the payload.

## Appointments — the TMF646 lifecycle (change #7)

An `appointment` is booked against a customer project and optionally one of its
sites (`customerProjectId` required, `siteId` nullable — both **readOnly /
non-patchable**; a PATCH naming either is a 400). It carries the TMF646 v4
shape: `category`, `description`, a required `validFor` time period
(`end > start`), `relatedParty[]` (participants `{id, role, name?}` — names are
display strings, never secrets), `relatedPlace`, `relatedEntity[]` (opaque
references, stored as-is) and the TMF646 `status` enum
`initialized | confirmed | cancelled | completed | failed`. An appointment is
**always created `initialized`** (`status` is not settable on create).

**The state machine (validated inside the DSQL transaction, with
whole-transaction OCC retry):**

```mermaid
stateDiagram-v2
    [*] --> initialized: POST /appointment
    initialized --> confirmed: PATCH status
    confirmed --> completed: PATCH status
    confirmed --> failed: PATCH status
    initialized --> cancelled: PATCH status
    confirmed --> cancelled: PATCH status
    completed --> [*]
    failed --> [*]
    cancelled --> [*]
```

- **The ADR-0018 reschedule rule:** the reschedule fields (`validFor`,
  `relatedPlace`, `relatedParty`) are patchable **only while `initialized`**;
  on `confirmed` a reschedule is refused with a 409 `StateConflict` — the
  window is fixed and a change requires cancel-and-rebook. (TMF646 does not
  forbid patching a confirmed appointment; this is a Galaxy behavior decision
  for a testable state machine.) A reschedule records **no** transition and
  publishes **no** event.
- Terminal states (`completed`, `failed`, `cancelled`) reject **any** further
  patch with 409; a disallowed transition (e.g. `initialized → completed`
  directly) is also a 409. A rejected change commits nothing and publishes
  nothing.
- Every accepted transition appends `{from, to, at, by}` to `transitions` and
  sets the matching timestamp column (`confirmed_at` / `completed_at` /
  `failed_at` / `cancelled_at`).
- `created_by` is derived from the verified JWT `sub`, never from the request
  body (threat-model R3).
- **Externally sourced appointments** (flowback, `add-appointment-flowback`)
  follow a **different** policy: the state machine above is the *native* rule
  — an external record is mutated only by the ingestion path (reschedules
  apply while `initialized` **or** `confirmed`, D7) and native `PATCH` on it
  is refused with a 409 (D8). See
  [Appointment flowback](#appointment-flowback-add-appointment-flowback).

## Appointment flowback (add-appointment-flowback)

Appointments scheduled in an **external fulfillment tool** (registered in the
integration hub, e.g. `ext-sched`) flow back into the single appointment view
as events — **one record per external appointment, no re-entry** (ADR-0031;
the hub side is documented in `services/integration-hub/README.md` › Inbound
appointment notifications).

### The flowback consumer

`project_management.flowback_consumer.handler` — a fourth Lambda entry, an
SQS event-source consumer (batch 10, `ReportBatchItemFailures`, structured
outcome log + `FlowbackOutcomes` metric) over the **pre-provisioned**
`galaxy-eventhub-project-management-flowback` queue + DLQ
(`maxReceiveCount` 5). The queue is fed by a **second deploy-time hub listener
registration** (callback `sqs:project-management-flowback`, query
`component=integration-hub`) — the delivered product-ordering consumer, its
queue and its bus rule are untouched (failure isolation: a poison flowback
message cannot stall order-event consumption). The consumer runs **no
JWT/Cedar step** (ingestion is system-initiated and makes no user-level
decision, D11 — the queue policy is the authorization boundary).

Per message, in order:

1. **Envelope parse** — the EventBridge event whose `detail` is the CloudEvents
   envelope; malformed → permanent ack (logged).
2. **Dedupe claim** — conditional `PutItem` on the platform dedupe table
   (`galaxy-event-dedupe`), claim key `project-management-flowback#<eventId>`,
   TTL 7 days; claim exists → ack (`outcome=duplicate`). The claim is
   **released** on a transient failure before raising, so a post-fix DLQ
   redrive reprocesses (the delivered operator path —
   `docs/runbooks/appointment-flowback.md`).
3. **Branch on `detail.type`** — the two hub types
   (`galaxy.integration-hub.Appointment{Create,StateChange}Event`) drive
   ingestion; any other `galaxy.integration-hub.*` type → dedupe + log, no
   behavior (the listener query future-proofs the channel).
4. **Ingestion transaction** (one OCC-retried DSQL transaction): resolve
   `projectRef` → `project_customer_project` and `siteRef` **verified to
   belong to the project** (parameterized SQL); unresolvable →
   `project_flowback_rejection` row (closed reason code + correlation id) and
   ack (permanent — never retried into a double effect). Resolvable →
   **match-first** `project_appointment` by
   `(source_system_id, source_external_ref)` → create / state-change /
   reschedule / no-op / reject per the pure flowback policy, with
   `created_by = 'system:' || source_system_id` and the delivered timestamp
   columns.
5. **Post-commit publish** — the delivered `events.publish_rows` path; the
   announcement outbox row is written **inside the same transaction** (below).
6. **Ack** — permanent outcomes (rejections, duplicates, malformed) ack;
   transient outcomes (DSQL/OCC exhaustion, publish-secret unavailability)
   release the claim + report the batch-item failure → SQS redelivery → DLQ
   after 5 attempts.

**Three independent idempotency layers:** the `eventId` claim, the
in-transaction `(system, external ref)` match (a re-sent create with a *fresh*
notification id still updates the one record — never double-creates), and the
`CREATE UNIQUE INDEX ASYNC` backstop on `(source_system_id,
source_external_ref)` (native rows carry `(NULL, NULL)` — distinct under
unique semantics, so the index constrains external rows only).

### Source attribution fields

`project_appointment` gains three additive typed columns (migrations
0115–0118): `source` (`native` | `external`, DEFAULT `native` backfills
existing rows), `source_system_id`, `source_external_ref`. The read path
serializes them as **readOnly** response fields — `source`, `sourceSystemId`,
`sourceExternalRef` — through the delivered `appointment_to_resource`; list
and get serve **both sources** through the delivered query, same scoping, same
`X-Total-Count`/`X-Result-Count` headers, `fields=` unchanged. `source` is
**immutable for the row's lifetime** (created native or external, never
flipped), and the three fields are outside the closed patchable set — a
merge-patch carrying them is a 400 naming the key (the tm-3 mass-assignment
proof).

### The flowback transition policy (pure module)

`project_management.flowback.apply_notification(record_state, notification)`
is a **pure function** (no I/O, no clock) — the states × notification
transition table, run inside the ingestion transaction against the row as
re-read at OCC-retry time (a stale notification's rejection is re-derived from
the committed state — permanent, acked, never retried):

| Record state | Create notification | State signal | Reschedule fields |
|---|---|---|---|
| *(no record)* | **apply** — insert (`source=external`); initial state `initialized` (default) or `confirmed` when signalled; **any other initial state rejected** `initial-state-not-allowed` | (a state signal for an unknown record is a create-with-state — same rule) | n/a |
| `initialized` | no-op duplicate | forward-only TMF646 transitions → **apply** + event; backward → reject `state-transition-not-allowed`; same state → **no-op** | **apply** (window re-validated); publishes nothing |
| `confirmed` | no-op duplicate | `completed` / `failed` / `cancelled` → **apply** + event; `initialized` → reject (backward); `confirmed` → no-op | **apply** — the D7 bound: reschedules apply while `initialized` **or** `confirmed` (the native ADR-0018 rule stays untouched for native records) |
| terminal (`completed`/`failed`/`cancelled`) | no-op duplicate | any state signal → reject `state-transition-not-allowed` (no resurrection) | **reject** `terminal-reschedule-not-allowed` |

The **closed rejection reason set** (all non-empty `code` + `reason` in the
audit row): `project-unresolvable`, `site-unresolvable`,
`initial-state-not-allowed`, `state-transition-not-allowed`,
`terminal-reschedule-not-allowed`, `payload-invalid` (defense in depth — the
hub ingress now enforces the same closed participant/place shape at
notification acceptance (review RC-1), so a hub-published event that still
fails the consumer's closed model should never occur). Every rejection:
record **unchanged**, audit row appended **in the same transaction** as the
(non-)change, structured log with `correlation_id`, **no event published**.

### Rejection audit table

`project_flowback_rejection` (migration 0119, inside the allocated 0115–0139
range): `source_system_id`, `source_external_ref`, nullable
`customer_project_id` (an unresolvable project has none), `event_id`
(**unique index**, 0120 — the second dedupe layer if a redrive ever slips past
the claim TTL), `reason_code` + `reason_message` (the TMF-`Error`-shaped
outcome — there is no HTTP responder on an event path, so the rejection is
expressed as a stored `code` + `reason` and a structured log), `correlation_id`,
`error_code`, `created_at` (async index, 0121 — the operations browse path).
The table is component-owned, not the `audit_record` trail of
`add-entity-audit-trail` (that change was undelivered when this design was
written; mirroring rejections into `audit_record` is a recorded additive
follow-up).

### Announcements (exactly once per change)

The consumer reuses the **delivered** event writers (the same spec builders
the native path uses — one envelope definition, no drift) writing into
`project_outbox` inside the same transaction:

- `AppointmentCreateEvent` **exactly once** — the first successful ingestion
  of an external appointment (not yet announced);
- `AppointmentStateChangeEvent` **per applied state change** — payload
  reporting the new state, the typed timestamp column set as the native path
  does;
- **the inbound event's `correlationid` is carried** into the announcement
  (processing runs under `use_correlation(inbound)`) — one notification traces
  end to end;
- applied **reschedules** publish nothing (neither a first ingestion nor a
  state change — the delivered native reschedule semantics) and **rejected
  flowbacks** publish nothing (the outbox row exists only inside successful
  transactions).

### The D8 native-mutation guard

The external system is **authoritative for its own appointments** — accepting
native edits would create two writers on one record with divergent truth.
`appointments.patch_appointment` (PATCH is the only mutation path;
cancellation is a status patch) checks the probe-loaded row **after the Cedar
decision and before any transaction**: `source == "external"` →
`409 StateConflict` — message names the system + external reference
("appointment is externally sourced (system 'ext-sched', external reference
'ext-appt-1'); the external system is authoritative"), commits nothing,
publishes no event, logged at WARNING with the correlation id. `source` is
immutable, so the probe-time check is sound. **Native-path behavior is
bit-for-bit unchanged** (the delivered appointment suite stays green
unmodified).

### Scoping (unchanged — D11)

External records are rows in `project_appointment` like any other: they
inherit the delivered `readProjectData` row-filter and per-item decisions —
an unassigned PM gets a TMF `403` with **no data**, and the ingestion path
makes **zero new Cedar policy** (no Cedar call at all on the consumer).

## Jeopardy roll-up and status reports (change #7)

**Jeopardy roll-up** — a **read-time aggregation** over the milestone jeopardy
delivered by #6 (design D4): no new table, no new event.
`GET /customerProject/{id}/jeopardySummary` lists every milestone in jeopardy
with its reason, grouped by the site(s) its underlying order covers — an order
spanning several sites lists the milestone under each covered site. Entries
clear automatically when the milestone's jeopardy clears (the aggregation reads
current state). Response shape:
`{customerProjectId, bySite: [{siteId, siteCode, siteName, milestones: [{id,
name, jeopardyReason, dueDate}]}]}`.

**Status reports** — an on-demand, recorded, exportable report per project
(design D5, ADR-0019):

- `POST /statusReport {customerProjectId}` (Idempotency-Key required) reads
  the live projections in one transaction and inserts an **immutable report
  instance** (`project_status_report`: `snapshot` jsonb + `generated_at` +
  `created_by`). The snapshot sections: `project`, `sites[]` (per-site
  progress), `milestones[]`, `jeopardySummary` (the roll-up above),
  `openRaItems[]` and `upcomingAppointments[]` (non-terminal, window not yet
  ended, ordered by window start). **Regenerating produces a new instance and
  never mutates an old one.**
- `GET /statusReport` (filter `customerProjectId`, newest first) and
  `GET /statusReport/{id}` retrieve recorded instances.
- `POST /statusReport/{id}/export` renders the stored snapshot to a PDF and
  returns a `StatusReportExportResult` `{reportId, format:
  "application/pdf", downloadUrl, expiresAt}`.

**The export path (security-relevant):**

- **Renderer:** **fpdf2** (pure Python, no native dependencies — ADR-0019),
  rendered with **plain-text APIs only (`cell`/`multi_cell`) — never
  `write_html`** and never template/markup interpretation of untrusted
  strings; control characters are stripped/rejected and every free-text field
  carries a Pydantic length cap (threat-model R7/R11). A render failure is a
  contained 500 with no internal detail.
- **Server-generated S3 keys:** the PDF is stored in the shared documents
  bucket under the **server-generated key
  `project-reports/{projectId}/{reportId}.pdf`** — both ids are UUID-validated
  **before** the key is constructed, so a caller cannot influence the key
  (threat-model R6). No caller-supplied URL is ever fetched (no SSRF surface).
- **Presigned URLs:** the download is a presigned GET URL with a **15-minute
  TTL** (`REPORT_DOWNLOAD_TTL_SECONDS`, default 900), **single-object scope**,
  generated **only after** the Cedar decision. The URL is a bearer credential:
  it appears **only in the response body — never in logs** (structured logs
  carry the report id, never the URL; threat-model R5).
- **Effect-free re-export:** re-exporting re-renders the same stored snapshot;
  the only write is the idempotent conditional `export_key` set
  (`UPDATE … WHERE id = %s AND (export_key IS NULL OR export_key = %s)`).

## Documents, notes and required documents (add-project-documents-and-notes)

Three additive surfaces on the delivered router (design › Handlers; ADR-0023):
the **document** resource (TMF667-shaped), the **note** resource (Galaxy-custom,
immutable) and the **required-document** configuration + computed status. All
inherit the delivered PM scoping (collection row-filter + per-item Cedar
decisions, fail closed) and the delivered TMF630 conventions (closed payloads,
required `Idempotency-Key` on commands, paging, `fields=`).

### The two-step presigned upload (ADR-0023)

No file byte ever transits the API. The upload is:

1. **Intent** — `POST /document/uploadIntent` with the metadata and the
   **declared** MIME type + size. Order of operations, each gating the next:
   parse → scope/belong-to validation → Cedar `manageProjectData` (**no
   presigned URL is ever issued before the decision**) → upload-policy check
   (declared size ≤ max, declared MIME on the allow-list, type in the
   vocabulary) → presigned PUT for a **server-generated staging key**. An
   intent stores nothing and publishes no event; a failed intent does not
   consume its idempotency key.
2. **PUT** — the browser PUTs the bytes straight to S3 against the presigned
   URL (`Content-Type` pinned via the signature; 15-min TTL).
3. **Confirm** — `POST /document` with the returned `uploadId`. The server
   re-runs validation, Cedar before any S3 call, then `HEAD`s the stored
   object — **declared values are never trusted; the stored type wins** — and
   re-checks the actual size and MIME against the policy. Then one DSQL
   transaction: copy staging → final → find-or-create the header under OCC →
   immutable version row → outbox row; best-effort staging delete post-commit
   (the 1-day lifecycle is the backstop). Exactly one outbox row per committed
   confirm; a rejected confirm publishes nothing.

**Versioning identity = (normalized name, type, scope).** Name normalization is
pinned: Unicode NFKC → casefold → trim → collapse internal whitespace
(`"SOW-2027"` ≡ `"sow-2027"`; `"SOW-2027"` ≠ `"SOW 2027"`). A confirm whose
identity matches an existing header bumps `current_version` via a conditional
`UPDATE … WHERE current_version = %s` inside the 40001/OC000 OCC retry — a
concurrent same-identity confirm yields exactly one header and versions 1+2 (a
lost race retries into version N+1, never a duplicate). Scope is the project
(`customerProjectId`, required) plus **at most one** of `siteId` / `orderId`
(a DB CHECK plus handler validation; a target outside the project is a 400
`ScopeTargetNotInProject`).

**S3 key layout (server-generated from validated UUIDs — no caller-supplied
path component ever reaches S3):**

- staging: `project-documents-staging/{projectId}/{uploadId}` — the presigned
  PUT target; a **1-day lifecycle rule** expires the prefix (the orphan
  backstop; `project-documents/` and `project-reports/` are excluded);
- final: `project-documents/{projectId}/{documentId}/v{n}` — immutable.

Downloads are 15-minute presigned GETs (`POST /document/{id}/content`) generated
**only after** the Cedar decision, carrying the stored file name via an RFC 5987
`filename*=UTF-8''` disposition and the stored MIME via
`response-content-type`. The URL is a bearer credential — response body only,
never logged. A presigned PUT **cannot** carry S3's `content-length-range`
condition (a POST-object-policy feature); the size bound is enforced at intent
(declared) and at confirm (stored-object HEAD).

### The upload policy — one SSM parameter, deploy-free (D4)

One SSM String parameter — `/galaxy/dev/project-management/document-policy` —
holds the restrictions as closed JSON:

```json
{
  "maxFileSizeBytes": 26214400,
  "allowedMimeTypes": ["application/pdf", "application/msword", "..."],
  "customDocumentTypes": []
}
```

The known type set (`sow`, `bom`, `msa`, `handoffForm`, `permit`) is
**code-level**; the effective vocabulary = known set ∪ `customDocumentTypes`
(each entry validated kebab/camel-case, unique). The reader caches the policy
for a **30-second monotonic in-process TTL** per Lambda execution environment;
a `GetParameter` failure (or a **malformed** parameter — a closed Pydantic
parse, so a typo can never widen restrictions) serves the **last-known-good**
policy if the cache holds one, and a cold environment with no cache and a
failed read refuses upload operations with TMF `503` `PolicyUnavailable` —
**fail closed, never accept an unvalidated upload**. Tightening caveat
(threat-model TM-3): while SSM is unavailable, warm environments keep serving
the last-known-good allow-list beyond the ≤30 s TTL — an SSM outage can delay a
restriction rollout.

**The parameter is seeded ONCE by a custom resource (RC-PD-1)** — not as a
CDK-managed `ssm.StringParameter` — so an operator's in-place edit survives
every redeploy (a template-managed value would be drift-corrected back to the
declared defaults). The seed CR creates the parameter only when absent, is a
no-op on Update and removes it on stack Delete. **Editing the policy is an SSM
parameter edit — no deployment** (procedure:
`docs/runbooks/deploy-dev.md` › §3o "Editing the document upload policy").

### Required-document configuration and the computed status

- `documentRequirement` rows (admin-only: list/create/delete; a scoped PM gets
  a 403) declare, per **product specification ref**, which document types are
  required (`UNIQUE (productSpecificationRef, documentType)`; duplicate → 409
  `StateConflict`). Configuration is read at query time — never cached — so a
  change is reflected immediately.
- `GET /documentRequirementStatus?customerProjectId[&siteId]` **computes** the
  checklist status on read (nothing stored): the project's **non-cancelled**
  linked orders are resolved by a read-forward to product-ordering (one
  `get_order` per active order; any failure → `503 UpstreamUnavailable` — a
  gate that cannot be computed is **never** reported satisfied or empty), the
  enabled requirement rows for the delivered spec refs are collected, and each
  required type is **satisfied** when a current-version document of that type
  exists at project scope **or** (site query only) at that site's scope.
  `satisfiedBy` is a deterministic pick (highest `last_updated`, then id); the
  aggregate `satisfied` is vacuously true with zero configured requirements.
  The response is a computed query result — **no `id`/`href`** (the
  `jeopardySummary` precedent). This is the queryable gate the handoff
  checklist (`add-pm-assignment-and-checklists`, roadmap #15) consumes; this
  component does not alter checklist behavior.

### Notes

A `note` is a Galaxy-custom, **immutable** TMF630-style entity with exactly one
target level (project, site of it, or order of it — the same at-most-one scope
rule and belong-to validation as documents). The author is the authenticated
caller's verified JWT `sub` (never client input); there is **no update path**.
Delete is gated by the in-domain **author-or-unrestricted-admin** check
performed **after** the Cedar `manageProjectData` decision — anyone else is
refused with a 403 and the note still exists. Delete is keyless; a repeated
delete of a gone note is an honest 404.

### Error model additions

Every rejection is a TMF `Error` (`code` = the HTTP status string). New reasons
alongside the delivered vocabulary: `FileTooLarge` (400 — message names the
configured limit), `UnsupportedMimeType` (400 — intent-declared or
confirm-stored), `UnknownDocumentType` (400), `ScopeTargetNotInProject` (400),
`UploadNotFound` (400 — confirm references an unknown/expired `uploadId`;
re-request an intent), `SecretPatternContent` (400 — user-controlled content
matches the platform outbox secret-guard pattern; the transaction rolls back,
the message names the offending **field only**, never the value),
`UpstreamUnavailable` (503 — the status read-forward), `PolicyUnavailable`
(503 — SSM cold-start failure). No error leaks: messages never contain S3 keys
beyond the caller's own uploadId context, presigned URLs, Cedar internals or
stack traces; the correlation id is always in the response header.

## The four-date model, SLA basis and derived status (add-four-date-model)

Every project site, its site services and its milestones now expose the **four
dates** — `requestedDate`, `committedDate` (the order's `expectedCompletionDate`,
the FOC), `forecastDate` (computed, or a PM override) and `actualDate` — the
**effective SLA basis date** `slaBasisDate` with its source `slaBasisSource`
(`committed` or `leadTimeFallback`), and a **derived status**
`derivedStatus`. Reads recompute the effective forecast and derived status
exactly at request time from the stored facts, the clock and the live at-risk
window with the shared pure module `galaxy_common.scheduling` (ADR-0040),
writing nothing; the persisted columns back the milestone `derivedStatus`
filter and transition detection (they trail a time boundary by at most one
5-minute evaluation). Design: `openspec/changes/archive/2026-12-28-add-four-date-model/design.md`;
ADRs 0039–0043.

- **Lead time (snapshotted) and at-risk window (live)** — the platform default
  lead time comes from the shared SSM parameter
  `/galaxy/<env>/platform/scheduling-defaults` (`galaxy_common.scheduling_config`,
  ADR-0039): shipped at **14 days** (bounds 1..365), snapshotted per order on
  `project_order.lead_time_days` at project ensure and lazy backfill, so a
  configuration change never alters an in-flight order. `atRiskWindowDays`
  ships at **0 (disabled)** (bounds 0..365) and is read live at every read and
  evaluation (≤ 30 s cache; invalid/missing → last-known-good or shipped
  defaults (14, 0) with the `SchedulingConfigFallbacks` metric).
- **SLA basis** — the committed date when set (source `committed`), otherwise
  the order acceptance date (`project_order.acceptance_date` — the UTC calendar
  date of the order's `creationDate` at `00:00:00Z`) plus the resolved lead
  time (`leadTimeFallback`). The requested date is **not** the SLA basis.
- **Site lead time** — the longest-path sum of product lead times over the
  order's `reliesOn`/`dependsOn` item relationships, exposed as
  `siteLeadTimeDays`: independent products give 14 days (acceptance 2027-01-15 →
  fallback basis 2027-01-29), a `reliesOn` chain gives 28 days (basis
  2027-02-12).
- **Derived status precedence** — `complete`, `cancelled` (order cancelled),
  `rejected` (order `rejected`/`failed`), `jeopardyHeld` (order `held`),
  `overdue` (SLA basis date passed and incomplete — derived, never entered,
  never `atRisk`), `atRisk` (effective forecast later than the basis, or within
  the configured window), else `onTrack`. A cancelled order's items derive
  `cancelled`, stop contributing to the active roll-up and never derive
  `overdue` or `atRisk`. A site's status aggregates its services in the same
  precedence.
- **Forecast recomputation** — a service's effective forecast is its product's
  forecast: max(acceptance date, prerequisite services' effective completion)
  plus the resolved lead time; a site's or milestone's forecast is the latest
  effective completion of its services (override when set, else computed; actual
  date when complete). A late completion recomputes downstream forecasts (A
  completes 2027-02-20 → B forecasts 2027-03-06, independent C stays
  2027-01-29); an early completion recomputes them earlier (B → 2027-02-03);
  unchanged inputs write nothing. The read models expose:
  `ProjectSite` (four dates, `slaBasisDate`/`slaBasisSource`,
  `siteLeadTimeDays`, `derivedStatus`), `SiteService` (`id`, `href`, `siteId`,
  four dates, `computedForecastDate`, basis/source, `derivedStatus`,
  `forecastOverridden`, `forecastOverride`) and `Milestone` (the same set, with
  `dueDate` = requested and `achievedDate` = actual retained as aliases).
  Direct entry of requested, committed, forecast or actual dates is refused —
  none is a patchable field.

### PM forecast override commands

An assigned project manager may override the effective forecast of a milestone
or site service — `PUT`/`DELETE /milestone/{id}/forecastOverride` and
`/siteService/{id}/forecastOverride` (Galaxy extension routes, contract 1.5.0;
`FORECAST` schema `ForecastOverrideSet` `{forecastDate, reason}`):

1. Authenticate (`401`) → load the target (unknown id → `404`) → resolve its
   project's customer → `manageProjectData` with the `assignedCustomers`
   context (deny `403` with no item data, policy service unavailable `503`,
   fail closed) → validate the closed payload: `forecastDate` a tz-aware
   `date-time` (a bare date → `400`; an offset timestamp is normalised to
   UTC), `reason` required, stripped non-empty, ≤ 500 characters, control
   characters rejected, unknown keys named → `400 InvalidInput`.
2. One DSQL transaction: set (or NULL on clear) `forecast_override_date`,
   `forecast_override_reason`, `forecast_override_actor` (the verified caller,
   never the payload) and `forecast_override_at`; write the audit entry
   (`projectSite` / `update`, `context {targetType, targetId, field:
   "forecastDate", oldValue, newValue, reason, overrideAction: "set"|"clear"}`);
   recompute the effective forecast, derived status and site/milestone roll-up
   with the shared module; diff; persist changed rows; write **one**
   `MilestoneStateChangeEvent` / `SiteStateChangeEvent` when the effective
   forecast or derived status changed.
3. Publish post-commit; the response is the updated resource (`200`). The
   stored `computed_forecast_date` is never overwritten, the override takes
   precedence over later recomputation from events, and a clear restores the
   computed forecast and is audited. A clear with no active override returns
   `200` unchanged and publishes nothing; a duplicate submission under the same
   `Idempotency-Key` returns the original result with one override and one
   event; a rejected command stores nothing, audits nothing as a change and
   publishes nothing. The override `reason` is never logged and never appears
   in any event body. (Accepted residual A-1: the target load precedes the
   per-item decision, so an unknown id returns `404` before a `403` to an
   unassigned caller — no item data is disclosed.)

### Event-fed recomputation and the orchestration consumer

- **Existing `component=product-ordering` queue** — adds the
  `ProductOrderAttributeValueChangeEvent` branch: `projection.refresh_order_dates(orderid)`
  re-reads the current order over M2M (the event is a trigger, not a data
  source, ADR-0015), refreshes the snapshot (`acceptance_date`,
  `lead_time_days`, `expected_completion_date`, `product_dependencies`) and the
  requested/committed dates, recomputes and announces transitions only. The
  existing product-ordering state-change branches are unchanged.
- **New `component=orchestration` registration** — a third deploy-time hub
  registration custom resource (`callback: sqs:project-management-orch`,
  `query: component=orchestration`) delivers orchestration events to a new
  queue, `galaxy-eventhub-project-management-orch` + DLQ (`maxReceiveCount` 5),
  consumed by a **second ESM** on the same consumer Lambda (`batch 10`,
  `ReportBatchItemFailures`). The branch is chosen by the consuming queue's
  component and validated: `detail.source == "urn:galaxy:orchestration"` and a
  known type set (the eight `galaxy.orchestration.*` plan-item/plan events);
  a malformed envelope or unknown type is a permanent ack — no write, no
  event. Events map to the order's items by the `(orderid, productOrderItemId)`
  pair only: an order not linked yet is a transient batch-item failure
  (redelivered, no partial write); an unknown item is a permanent ack.
  - `PlanItemDateChangeEvent` — records `actual_date = max(existing,
    payload.actualDate)` when present and recomputes.
  - `PlanItemStateChangeEvent` (`completed`/`cancelled`/`skipped`/
    `compensated`) and `PlanItemFalloutEvent` — recompute from committed state.
  - `PlanItemAtRiskRaised/ClearedEvent`, `PlanJeopardyRaised/ClearedEvent`,
    `PlanItemFalloutEvent` — set or clear the item's jeopardy, normalise
    `jeopardyReason` (≤ 500 chars, control characters stripped, never stored
    verbatim) and recompute the milestone roll-up.
  - `OrchestrationPlanStateChangeEvent(cancelled)` — calls
    `refresh_rollup(orderid)` (items cancelled; exactly one cancellation
    announcement per affected site/milestone, then never again — SV-ADV-2).
  The legacy non-prefixed jeopardy-signal branch is retained as the fallback
  `else`; dedupe claims on `project-management#<eventId>` after commit.

### Scheduled evaluator

`project_management.evaluator.handler` — the **fifth Lambda**, an EventBridge
Scheduler target (`rate(5 min)`, timeout 60 s, memory 512 MB, minimal role:
DSQL connect, publisher M2M secret read, exact-ARN `ssm:GetParameter`, hub
publish over HTTPS; no Verified Permissions, SQS or idempotency table). It
ignores its event, reads the scheduling defaults through the cached reader,
iterates `project_order` rows whose `order_state` is not
`completed`/`failed`/`partial`/`cancelled`/`rejected` with keyset pagination
(page 100, 60 s / 512 MB budget), lazy-backfills a NULL snapshot
(`acceptance_date = created_at` UTC date, `lead_time_days` = current default,
`product_dependencies = []`), and per order in one order-scoped transaction
computes service forecasts, derived statuses, site roll-up and milestone,
diffs against the persisted columns, updates only changed rows and writes one
`SiteStateChangeEvent` / `MilestoneStateChangeEvent` per transition (published
post-commit). A per-order failure is absorbed; the pure diff converges on the
next pass. Metrics: `ProjectEvaluatorOrders`, `ProjectDerivedStatusTransitions`,
`ProjectEvaluatorTransitions`, `SchedulingConfigFallbacks`.

### Events and migrations

- **`galaxy.project-management.SiteStateChangeEvent`** (new) — one per site
  date or derived-status transition; subject the site id; body carries the
  site's four dates, SLA basis date/source, `siteLeadTimeDays`, derived status
  and rolled-up status. **`MilestoneStateChangeEvent`** (existing type) gains
  the four dates, SLA basis date/source, derived status and `forecastOverridden`
  — never the override reason. Both carry a populated `correlationid` (and
  `orderid` where the resource is order-tied), are written in the same
  transaction as the change and are emitted only on transitions: unchanged
  recomputation, a redelivered event and a rejected command publish nothing.
- **Data and migrations** — twenty-two additive migrations `0123`–`0144` — the
  migration range **0123–0144** inside the allocated **0123–0152** range (next
  free `0153`) — one DDL statement per file, all columns nullable with no
  `DEFAULT`: `project_order`
  (`acceptance_date`, `lead_time_days`, `expected_completion_date`,
  `product_dependencies` jsonb); `project_order_item` and `project_milestone`
  (`requested_date`, `committed_date`, `computed_forecast_date`, `actual_date`,
  `sla_basis_date`, `sla_basis_source`, `derived_status`; the override columns
  `forecast_override_date/reason/actor/at` on both); `project_site`
  (`requested_date`, `committed_date`, `computed_forecast_date`, `actual_date`,
  `sla_basis_date`, `sla_basis_source`, `site_lead_time_days`,
  `derived_status`). Seven-value `derived_status` CHECK
  (`complete`, `cancelled`, `rejected`, `jeopardyHeld`, `overdue`, `atRisk`,
  `onTrack`) and two-value `sla_basis_source` CHECK
  (`committed`, `leadTimeFallback`) added `NOT VALID` then validated
  asynchronously; four `CREATE INDEX ASYNC` indexes
  (`project_milestone.derived_status`, `project_order_item.derived_status`,
  `project_site.derived_status`, `project_order.expected_completion_date`).
  Legacy rows backfill lazily (evaluator / consumer) — no data migration. No
  new secret, no agent/UI/simulator change; `packages/api-clients` is
  regenerated from contract 1.5.0.

```mermaid
flowchart LR
    PO["product-ordering: ProductOrderAttributeValueChangeEvent"] --> CNS["consumer (component=product-ordering queue)"]
    ORC["orchestration: PlanItemDateChange / State / AtRisk / Jeopardy events"] --> CNX["consumer (component=orchestration queue)"]
    EVAL["5-minute evaluator Lambda"] --> DB[("project_order, project_order_item, project_site, project_milestone")]
    CNS --> DB
    CNX --> DB
    DB --> R["reads recompute effective forecast + derivedStatus (writes nothing)"]
    DB --> EV["SiteStateChangeEvent / MilestoneStateChangeEvent (transitions only)"]
    PM["PM: PUT/DELETE forecastOverride"] --> DB
```

## Release-driven hierarchy (add-project-hierarchy-model)

Rollout groups as sub-projects, releases as execution batches, the site
release lifecycle state with the derived change path, and the internal M2M
release view. Design › Workflows / Handlers; ADR-0046 (the PM tables and the
derived change path); spec delta
[`openspec/changes/archive/2026-12-29-add-project-hierarchy-model/specs/project-management/spec.md`](../../openspec/changes/archive/2026-12-29-add-project-hierarchy-model/specs/project-management/spec.md).

### Rollout groups — sub-projects with their own project manager

A customer project contains zero or more **rollout groups**, each with its own
id, name, owning project, **optional own project manager** and member sites.
A group without an own PM is governed by the project's PM. Managed through
TMF630 REST commands with `Idempotency-Key`, customer-scoped authorization and
the fail-closed Cedar action **`manageRolloutGroup`** (an unavailable policy
service is `503 PolicyServiceUnavailable`, never access):

- **Create** (`createRolloutGroup`, closed body `RolloutGroupCreate`): an
  empty, missing or **whitespace-only** name → 400 with no group created; a
  duplicate under the same key returns the original result (idempotent on both
  the sync REST and the async command entry).
- **Rename** (`updateRolloutGroup`, merge-patch closed against `{name}`).
- **Own-PM assign** (`assignRolloutGroupManager`): the own PM must be an
  **active project manager assigned to the project's customer** — a manager of
  another customer or a non-PM → 400 with the manager unchanged.
- **Site membership** (`assignRolloutGroupSite` / `removeRolloutGroupSite`): a
  site is in **at most one group** (re-assign → 400 naming the site); a site
  leaves only while `unreleased` — removing a **released** site → 409
  `SiteReleased`.

Every accepted change publishes exactly one event (below); rejected and
duplicate commands publish nothing.

### Releases — execution batches within a rollout group

A **release** belongs to exactly one rollout group and holds one or more of
that group's sites; one group may have many releases and a site is in at most
one release. Managed through the fail-closed Cedar action **`manageRelease`**:

- **Create** (`createRelease`, closed body `ReleaseCreate`): created
  **`pending`**; an empty release → 400.
- **Membership** (`addReleaseSite` / `removeReleaseSite`): allowed **only
  while `pending`** — a membership change on a released release → 409; a site
  of another group or already in a release → 400.
- **Release** (`releaseRelease`): the atomic release runs in **one** DSQL
  transaction inside `galaxy_common.db.transaction()` with OCC retry — it
  flips the release to `released` (`released_at = now()`) and every site
  `unreleased → released`, writing one `ReleaseStateChangeEvent` + one
  `ProjectSiteStateChangeEvent` per site and one audit entry per site
  (`stateChange`, old/new release state, correlation id) as outbox rows in the
  **same** transaction. Refusals: an already-`released` release under a **new**
  key → 409 `ReleaseAlreadyReleased` (the same key returns the original result
  via idempotency); a batch holding an already-`released` site → 409
  `SiteAlreadyReleased` naming the site and its state — the release stays
  `pending`, no site changes, no event. A duplicate command under the same key
  transitions the sites **once**.

### Site release lifecycle state and change path

Every project site carries a **release lifecycle state** — `unreleased`
(registered from an agreement-path umbrella order) or `released` (its release
was released, or a transactional-path order auto-released it) — and exposes
its **change path**, all **derived at read time and never stored** (ADR-0046):

| Condition | `releaseState` | `changePath` |
|---|---|---|
| registered from an umbrella order, no release yet | `unreleased` | `inPlace` |
| released, not live — including a released site with **no active service yet** | `released` | `inFlightChange` |
| **live** — released, ≥ 1 active service, and every active service of its released execution orders `completed` | `released` | `changeOrder` |

`live` is a **condition, not a stored state**. Sites registered **before** this
change start `released` in no release (the delivered order feed placed no
release gate on them) — a data migration (0154 backfill), **not** a state
change: no event, no audit entry, and a second backfill run is a no-op.

### The order-feed projection follows the intake path

The consumer reads the order's `orderClassification` (carried on
`ProductOrderCreateEvent`) and the project reference, and in the same
idempotent transaction:

- a **transactional-path** order **auto-releases** the project — its sites are
  registered `released` in a single release under a **default rollout group**,
  with no manual release step;
- an **umbrella order** registers its sites **`unreleased`**, held in **no**
  release;
- a **child order** joins the project named by its `projectReference` and
  links to its existing released site — no new site or release.

The find-or-create mechanics are kept (idempotent under redelivery, never
blocking or failing acceptance). An umbrella order's **milestone** is derived
from its **child orders'** items — not the umbrella's own (with none yet,
neither in jeopardy nor achieved) — and re-derived on child acceptance/state
events. Per-site delivery and roll-up are computed **only from the site's
released execution orders** — umbrella-order items never appear as site
services and never contribute.

### The internal releaseView read (M2M-only)

`GET /customerProject/{id}/releaseView` (`getProjectReleaseView`) is the
**internal M2M read** product-ordering's `ProjectClient` uses at child-order
intake: Cedar **`readProjectReleaseView`**, bound by an additive policy to
`sourceComponent == "product-ordering"` — **a user token is denied** (it is
never part of the PM user REST surface). The bounded read model returns the
project's identity, customer, state and every site's release state / change
path / group / release in one GET. A project with **no** groups, releases or
sites returns **200 with empty collections, never 404** — a 404 is reserved
for a named project/site that does not exist, so the client never mistakes an
empty hierarchy for a permanent validation failure.

### Error model additions (hierarchy)

TMF `Error` throughout (`code`, `reason` required). New reasons alongside the
delivered vocabulary (design › Error model): `InvalidInput` (400 — empty/
missing group name, empty release, a non-patchable field, a closed-payload
violation), `Forbidden` (403 — caller not assigned to the project's customer,
Cedar deny), `NotFound` (404 — unknown group/release/site/project id),
`SiteReleased` (409 — removing a `released` site from its group),
`ReleaseAlreadyReleased` (409 — releasing an already-released release under a
new key), `SiteAlreadyReleased` (409 — a site in the release batch is already
`released`), `PolicyServiceUnavailable` (503 — Cedar outage on the new
commands; fail closed, never access). Rejections store nothing and publish
nothing; a re-submission with the same `Idempotency-Key` returns the original
rejection.

## Async command entry (change #7, design D6)

Every inbound command of change #7 (appointment create/patch, report
generation) **and every rolloutGroup/release command of
`add-project-hierarchy-model`** is accepted **both** synchronously (REST)
**and** asynchronously through the SQS command queue `project-management-commands`
(+ DLQ, `maxReceiveCount` 5, event-source mapping, batch 10,
`ReportBatchItemFailures`). The consumer
(`project_management.command_consumer.handler` → `commands.py`) invokes the
**same** command handlers the REST router uses — one domain service, one
result — through the **shared** principal-scoped `IdempotencyGateway` (the
record key is entry-independent, so a sync and an async submission of the same
command share one idempotency record). The hierarchy commands ride the
delivered generic command envelope unchanged: the command names are in the
`CommandName` vocabulary and the `_COMMAND_HANDLERS` registry, the envelope
`payload` is validated by the **same** closed REST body models the router uses
(`RolloutGroupCreate`, `RolloutGroupPatch`, `RolloutGroupManagerCommand`,
`RolloutGroupSiteCommand`, `ReleaseCreate`, `ReleaseSiteCommand`), and the
consumer supplies unchanged the trusted-producer principal assertion, the same
Cedar decision per message (no internal-command shortcut), the shared
idempotency gateway, the permanent-reject vs transient-redelivery
classification and the outcome log + metric — **no new consumer, queue or
DLQ**. A key is **never shared across commands**: replaying a group-create key
against `POST /release` does not return the group result nor skip the release.

**Message envelope** (closed Pydantic model — an absent/malformed field is a
permanent reject):

```json
{
  "command": "createAppointment | patchAppointment | generateStatusReport",
  "payload": { "...": "the same body the REST operation takes" },
  "idempotencyKey": "caller-supplied key",
  "correlationId": "propagated end to end",
  "principal": { "sub": "<cognito sub>", "roles": ["customerProjectManager"] }
}
```

**The R1 trust invariant (stated in `commands.py` and pinned with a test):**
the envelope `principal` is an **assertion by a trusted producer** —
`sqs:SendMessage` on the command queue and DLQ is restricted to trusted
internal principals in CDK (queue policy; no user-facing or cross-service
write). Given that restriction the consumer may rebuild the acting context
from `principal`; without it the assertion would be an impersonation vector.
The consumer **fails closed**: an absent/malformed `principal`, an unknown
`command` or an invalid envelope is a **permanent reject** (logged + acked,
never executed), and it makes the **same Cedar decision the REST path makes on
every message** (threat-model R9 — no internal-command shortcut).

**Error classification (layered):** **permanent** failures (400/403/404/409-class
outcomes — including a stale command's rejected transition) are logged + acked,
never retried into a double effect; **transient** failures (DSQL/OCC
exhaustion, policy service unavailable, S3 failure) raise → SQS redelivery →
DLQ after 5 attempts. There is **no response queue** — the result is
observable through the authorized API, and the consumer logs the structured
outcome (`outcome=processed|duplicate|rejected-permanent|failed-transient`).

## PM scoping (design › §5)

Reads and writes go through the delivered `galaxy_common.policy.authorize`
helper unchanged — project-management holds **no** assignment state; the
caller's `identity_customer_assignment` rows are read at decision time and
passed as `assignedCustomers` (the delivered ICA-09 pattern). Two new Cedar
actions: `readProjectData` and `manageProjectData`.

- **Collection reads**: one collection decision (`resource=ProjectCollection`),
  then a **row-filter** — a PM sees only assigned customers' rows; sub-resource
  collections inherit the scoping through their project's join. Filtering by an
  **unassigned** customer → 403.
- **Direct items** (`get*` and the writes): a **per-item** decision
  (`resource=ProjectRecord`, `target_customer=<the item's customer>`) — an
  unassigned PM gets a TMF `403` with **no item data**.
- **Writes** require `manageProjectData` (PM and order-operations roles,
  scoped to assigned customers). Admins pass via the delivered
  `adminFullAccess` blanket permit.
- **Fail closed:** a Cedar deny → 403 + `denied` audit entry; an unavailable
  policy service → 503 `PolicyServiceUnavailable` + `failed` audit entry — no
  request proceeds without a decision.

## Event-fed projection (design › §3)

The consumer (`project_management.consumer.handler`) is an SQS event-source
entry (batch 10, `ReportBatchItemFailures`) with **two** hub-registered
delivery queues: the delivered `component=product-ordering` queue and — since
`add-four-date-model` — the `component=orchestration` queue
(`galaxy-eventhub-project-management-orch` + DLQ; see
[Event-fed recomputation and the orchestration consumer](#event-fed-recomputation-and-the-orchestration-consumer)).
It is **plain event-driven** — idempotency comes from event deduplication plus
the find-or-create / re-derive logic, not an idempotency gateway. The
`ProductOrderAttributeValueChangeEvent` branch (`refresh_order_dates`) and the
`galaxy.orchestration.*` plan-item branch are described in that section.

- **Events are triggers, not data sources** (ADR-0015 pattern). For every
  trigger the consumer reads the **current** order from product-ordering
  (`GET /productOrder/{id}`, dedicated M2M token, fixed `PRODUCT_ORDERING_BASE_URL`
  — no caller-supplied URL, no SSRF surface), so a stale, forged or
  out-of-order event cannot poison the projection.
- **Dedupe before any side effect:** every message is deduplicated on
  `detail.data.eventId` against the platform event-dedupe table
  `(consumer="project-management", eventId, TTL)` — redelivery, a sweeper
  republish and a DLQ redrive are effect-free.
- **`ensure_project(order_id)`** (acceptance / state change): resolve the
  order's `relatedParty` customer through **party-account**
  (`resolveReferenceByExternalId` — the authoritative registry; an
  unresolvable customer is transient → DLQ, never a phantom project, D12) →
  find-or-create the customer's single active `orderFeed` project (D2, partial
  unique index) → register the order's `place[]` sites deduplicated by
  `(project, site_code)` (D6) → link the order + one item row per item (state
  mirrors the order state until orchestration delivers item-level signals, D4)
  → derive the milestone (`due_date = requestedCompletionDate`, D7). Events are
  appended **only for new rows**.
- **`refresh_rollup(order_id)`** (state change / cancellation): update the
  order + item states, recompute each affected site's `rolledUpStatus`
  (cancelled items shown as cancelled and **excluded from the active roll-up**),
  re-evaluate each affected milestone (`achieved` when all its order's items
  are in a final successful state). `MilestoneStateChangeEvent` only when a
  milestone's state or jeopardy actually changed.
- **`apply_jeopardy(...)`** (forward seam): validate the pinned payload, set
  the item's jeopardy, **recompute the milestone's jeopardy from the projection
  rows** (any underlying item in jeopardy → milestone in jeopardy, reason names
  only the item id; all recovered/complete → clears) — never trust a raw
  signal.
- **Error classification (layered):** **permanent** failures (malformed
  envelope, unknown order) are logged + acked; **transient** failures
  (product-ordering / party-account 5xx/timeout, OCC exhaustion) raise → SQS
  redelivery → DLQ after 5 attempts. Feeding is asynchronous — it **never
  blocks or fails order acceptance**.
- **No Cedar call in the consumer** — the queue policy is the authorization
  boundary (the delivered AR-1 pattern).

## Events (design › §1; `contracts/asyncapi/project-management.yaml`)

Twenty event types (contract 1.3.0), written through the transactional outbox
(`project_outbox`, the row committed in the **same DSQL transaction** as the
change) and published post-commit through the hub boundary with the
component's dedicated M2M client bound to `sourceComponent ==
"project-management"` (named-Client publish binding — it can never forge
another component's events):

| Event | Emitted by | When |
|---|---|---|
| `galaxy.project-management.CustomerProjectCreateEvent` | consumer | a new project is created (event-fed or manual) |
| `galaxy.project-management.CustomerProjectStateChangeEvent` | write handlers | a project patch changes `state` |
| `galaxy.project-management.MilestoneStateChangeEvent` | consumer, evaluator, forecast-override commands (`add-four-date-model`) | a milestone state, jeopardy, date or derived-status transition — the expanded payload carries the four dates, SLA basis date/source, derived status and `forecastOverridden` (never the override reason) |
| `galaxy.project-management.SiteStateChangeEvent` | consumer, evaluator, forecast-override commands (`add-four-date-model`) | a project site's date or derived-status transition — the payload carries the site's four dates, SLA basis date/source, `siteLeadTimeDays`, derived and rolled-up status |
| `galaxy.project-management.RaItemStateChangeEvent` | write handlers | a RAID item status transition |
| `galaxy.project-management.ProjectTaskStateChangeEvent` | write handlers | a task status transition |
| `galaxy.project-management.AppointmentCreateEvent` | write handlers + command consumer (change #7) + **flowback consumer** (`add-appointment-flowback`) | an appointment is booked — carries the **full created `Appointment` resource** (referenced from the OpenAPI schema — one definition, no drift). On the flowback path: the **first successful ingestion** of an external appointment, exactly once, with the inbound event's `correlationid` carried |
| `galaxy.project-management.AppointmentStateChangeEvent` | write handlers + command consumer (change #7) + **flowback consumer** (`add-appointment-flowback`) | an appointment's status transition is accepted — carries `{appointment: {id, status}}` (mirrors the `MilestoneStateChangeEvent` shape). On the flowback path: one event per **applied** external state change (reschedules and rejections publish nothing) |
| `galaxy.project-management.DocumentCreateEvent` | document confirm (`add-project-documents-and-notes`) | a document's **first** version is committed (version 2+ publishes `DocumentVersionCreateEvent` instead) — metadata only: **no S3 URLs, no file bytes** |
| `galaxy.project-management.DocumentVersionCreateEvent` | document confirm | a new version of an existing document is committed |
| `galaxy.project-management.NoteCreateEvent` | note create | a note is committed — carries the note text (the outbox secret-guard runs on the envelope before the row write) |
| `galaxy.project-management.NoteDeleteEvent` | note delete | a note is deleted |
| `galaxy.project-management.RolloutGroupCreateEvent` | hierarchy write handlers (`add-project-hierarchy-model`) | a rollout group is created — exactly one per create commit; carries the created `rolloutGroup` resource |
| `galaxy.project-management.RolloutGroupStateChangeEvent` | hierarchy write handlers | a group change is committed — rename, own-PM assign/clear or site membership change; names the group and its changed fields |
| `galaxy.project-management.ReleaseCreateEvent` | hierarchy write handlers | a release is created (state `pending`) — exactly one per create commit; carries the created `release` resource |
| `galaxy.project-management.ReleaseStateChangeEvent` | hierarchy write handlers | a release is **released** **or** a pending release's membership changes — names the release, its state and membership |
| `galaxy.project-management.ProjectSiteStateChangeEvent` | hierarchy write handlers (release commit) | **per site**, on the release commit (`unreleased → released`) — names the site and its new (and previous) release state |

Envelope invariants: `source = urn:galaxy:project-management`, `subject` = the
resource id (for the appointment events, **the appointment id**),
`correlationid` always (the acting request's correlation id, or on the
event-fed path the trigger event's), `orderid` where an order tie exists
(project created from / milestone derived from an order) — **the two
appointment events carry no `orderid`**: neither event name contains `Order`
and appointments carry no order tie, so the hub's deterministic order-scope
rule does not require the extension (change #7 design D8). The four
document/note events (`add-project-documents-and-notes`) carry `orderid`
**exactly when** the resource is order-tied (scope `orderId`) — project- and
site-scoped documents and notes carry none. **The five hierarchy events
(`add-project-hierarchy-model`) carry no `orderid`** — groups, releases and
site release states are not order-tied. `data.eventId` ==
envelope `id` (consumers dedupe on it). Publication is **at-least-once** — the
EventHub sweeper republishes anything unpublished past 60 s
(`GALAXY_OUTBOX_TABLES` includes `project_outbox`). A **rejected change
publishes nothing** (400/403/409 paths emit no event — the outbox row is
written only inside the successful transaction); a **reschedule** (no state
change) and every read emit nothing. `assert_no_secrets` runs on every outbox
envelope before the row write (participant names are display strings, never
secrets; no presigned URL or credential rides any payload). Publish failure is
absorbed post-commit (recovered by the sweeper — not an API error). The
`SiteStateChangeEvent` and expanded `MilestoneStateChangeEvent` of
`add-four-date-model` are emitted **only on transitions** — one per transition,
none on unchanged recomputation, redelivered events, rejected commands or
idempotency replays — and never carry the forecast override `reason`.

## Entity audit trail (add-entity-audit-trail)

Sites, tasks and RAID items carry the same immutable audit trail as the
order-side entities — append-only, written **in the same DSQL transaction** as
the state change, PII-redacted and secret-guarded by the shared
`galaxy_common.audit` library (see `packages/py-common/README.md` › audit).

- **Table:** `project_audit_record` (migrations `0090_project_audit_record.sql`
  + `0091_idx_project_audit_record_entity.sql`; `CREATE INDEX ASYNC
  (entity_type, entity_id, recorded_at)`). No foreign keys. Vocabularies:
  `entityType` ∈ `projectSite | projectTask | raItem`, `action` ∈
  `create | update | stateChange`, `actorType` ∈ `human | system | agent`.
  `entity_id` is the entity's resource uuid (PM entities have no business
  keys); the `order_id` column exists but is **always NULL** (PM entities are
  not order-keyed — milestone order refs live in `context`).
- **Write hooks** (`src/project_management/audit.py` — one `audit.write()`
  call inside each existing OCC-guarded transaction):

  | Transaction | Entry |
  |---|---|
  | `consumer.py` projection transactions | site `create` / `update` (attribute changes; actor = component/`system` on the event path — the site-writer seam attributes the submitting system once change #9's enrichment writes land); milestone due-date changes → one `update` entry **per site the milestone's order is delivered to** (join milestone → `project_order` → `project_order_site` → site; showcase single-site orders → exactly one entry), `context {milestoneId, orderId, field: "dueDate", oldValue, newValue}` |
  | `writes.py` task/RAID command transactions | `create` (creation), `update` (patch incl. owner assignment — old value empty, new = assignee id; due-date change), `stateChange` (status transition, completion, closure, recall) — actor = the delivered `_actor()` (fail closed, never `"anonymous"`); `Idempotency-Key` replays are answered from the idempotency store without re-entering → no second entry |

- **Read surface:** `GET /tmf-api/projectManagement/v5/auditRecord`
  (`listAuditRecord`, contract 1.4.0) — `recorded_at` descending, filters
  `entityId` / `entityType` / `action` / `actorId` / `actorType` /
  `createdFrom` / `createdTo` (**no `orderId` filter** — PM entities are not
  order-keyed), TMF630 paging and `fields=` selection. **Write methods are
  refused router-side with a TMF-shaped 405** (`MethodNotAllowed`, TMF `Error`
  body). Validation order: `fields=`/filter validation (400) → authorize
  (403/503) → entity existence (404) → query (200).
- **Authorization — inherited unchanged (ICA-09, ADR-0011):** a read with
  `entityId` first makes the collection-level `readProjectData` decision (a
  denied caller is refused **403 before any existence check** — probing an
  unknown `entityId` is not an existence oracle, m-2107), then resolves
  entity → parent project → `customer_external_id` and makes the per-item
  decision: unassigned caller → **403 with no entries disclosed**, unknown
  entity → 404. A collection read without `entityId` is **row-filtered to the
  assigned projects** (the delivered `_collection_row_filter` pattern —
  listing cannot leak other customers' entities either).

## Forward seams (delivered, inert until their producers/consumers land)

- **Jeopardy producer — orchestration (skeleton #6, `add-orchestration`):**
  the milestone-jeopardy trigger is an orchestration-owned event. The
  consumer-side payload is **pinned** in the AsyncAPI contract —
  `{orderId, orderItemId, jeopardy, reason, at}` — and the consumer branches on
  the **pinned payload, not the event name**, so the exact name/envelope is
  safely reconcilable when skeleton #6 lands without changing this component.
  Until then no such events exist and the consumer leg is **inert**; the test
  suite seeds the signal directly (the roll-up logic is delivered and
  unit-tested).
- **Project Portal (roadmap #20–23):** consumes the eleven events (the live
  AppSync-Events feed) and this contract as the generated-client source for
  `packages/api-clients`. No Portal screens ship here (the appointment/report
  screens are roadmap #22–23).
- **project-status agent (roadmap #13):** wraps this API as its MCP tool
  surface through AgentCore Gateway. The contract is kept strictly
  TMF630-conformant (the custom resources clearly marked) so it doubles as the
  tool surface without rework; until the agent lands, everything these APIs
  return is **untrusted tool output** for any future agent — prompt-injection
  safe, no side effects without the `identity-access` permission model. The
  **tool manifest already ships** (`mcp/tool-manifest.json` — 23 tools,
  validated 1:1 against the contract by `mcp/validate_manifest.py`): the
  nine hierarchy tools (`createRolloutGroup`, `updateRolloutGroup`,
  `assignRolloutGroupManager`, `assignRolloutGroupSite`, `removeRolloutGroupSite`,
  `createRelease`, `addReleaseSite`, `removeReleaseSite`, `releaseRelease`)
  mirror the contract operationIds; every call carries the **calling user's**
  Cognito token (`authMode: callerToken`, no service-account bypass) so the
  same Cedar decisions scope every tool; side-effecting tools require an
  explicit user confirmation turn + a per-user Verified Permissions check;
  eval cases for the hierarchy reads and rejection reasons live in
  `mcp/evals/` (execution deferred until the `ai-agents` runtime lands — no
  `agents/` directory in the tree). The internal `releaseView` read is
  **M2M-only** and is deliberately **not** an agent tool.

## Data model (design › §2)

Aurora DSQL tables (migrations in `migrations/`, one DDL statement per file;
enums are `text` + CHECK; every filter/sort field is a typed column with a
`CREATE INDEX ASYNC`): `project_customer_project` (the partial unique index
`WHERE source='orderFeed' AND state='active'` enforces one active order-fed
project per customer, D2), `project_site` (unique `(customer_project_id,
site_code)` — the D6 dedup key), `project_order` (unique `order_id`),
`project_order_site`, `project_order_item`, `project_milestone` (unique
`order_project_id` — one milestone per order, D7), `project_ra_item`,
`project_task` (typed `status` CHECK columns; append-only `transitions` jsonb
log, D9); plus `outbox/0001..0002` — `project_outbox`, derived
statement-for-statement from py-common's `OUTBOX_DDL` (parity test).

Change #7 adds two tables (migrations `0021`–`0028`, continuing the numbering;
plain `REFERENCES` FKs without CASCADE):

- **`project_appointment`** — one row per booked appointment. Typed columns
  for everything filtered or sorted: `customer_project_id` (NOT NULL FK),
  `site_id` (nullable FK), `status` (CHECK over the TMF646 enum),
  `valid_for_start` / `valid_for_end` `timestamptz` (the
  upcoming-appointment query sorts on `valid_for_start`; CHECK
  `valid_for_end > valid_for_start`), plus the transition timestamp columns
  (`confirmed_at` / `completed_at` / `failed_at` / `cancelled_at`) and
  `created_by`. The TMF646 opaque parts — `related_party`, `related_place`,
  `related_entity` — and the append-only `transitions` jsonb log are `jsonb`,
  never filtered on. Four async indexes (project, site, status, window start).
- **`project_status_report`** — one row per generation; **insert-only** (the
  instance is immutable; the only write path is the idempotent `export_key`
  set on export). Typed `customer_project_id` FK, `generated_at timestamptz`
  (indexed desc for "latest report" and the newest-first list), `snapshot`
  `jsonb` (the immutable report body — never filtered on), `export_key` text,
  `created_by`. Two async indexes.

No new platform tables: command idempotency (sync **and** async) uses the
shared `galaxy-idempotency` table; consumer dedupe uses the platform
event-dedupe table.

`add-entity-audit-trail` adds one table (migrations `0090`–`0091`, inside the
block allocated on the board, m-1647): **`project_audit_record`** — the
append-only audit trail (shape and hooks: see
[Entity audit trail](#entity-audit-trail-add-entity-audit-trail) above).

`add-appointment-flowback` adds additive columns and one table (migrations
`0115`–`0121`, inside the allocated 0115–0139 range — the parallel cluster's
merge-time renumbering headroom): **`project_appointment`** gains the typed
`source` / `source_system_id` / `source_external_ref` columns (the
`(source_system_id, source_external_ref)` unique index ASYNC is the
double-create backstop; native rows `(NULL, NULL)` are distinct) and
**`project_flowback_rejection`** — the append-only rejection audit (unique
`event_id` index = the redrive dedupe backstop; `created_at` async index for
the operations browse path). No delivered table is altered destructively; no
backfill (the `source` DEFAULT backfills to `native`).

`add-project-documents-and-notes` adds four tables (migrations `0060`–`0073`,
inside the factory's disjoint 0060–0089 allocation; parent before child):
**`project_document`** — the versioned header: `name` + `name_key` (the
normalized identity), `document_type`, the scope triple with `scope_key` under
a CHECK (at most one of site/order), `current_version`, author from the JWT;
the unique identity index `(name_key, document_type, customer_project_id,
scope_key)` is the versioning invariant, plus project/site/order/type async
indexes. **`project_document_version`** — immutable rows,
`UNIQUE (document_id, version)` (the second invariant layer) + async index.
**`project_document_requirement`** — `UNIQUE
(product_specification_ref, document_type)`, `enabled`, spec-ref async index
(configuration data, read at query time). **`project_note`** — text CHECK
1..4000, the same scope CHECK, `(customer_project_id, created_at DESC)`
composite index + site/order indexes. No backfill (the required-type
configuration starts empty).

`add-four-date-model` adds additive columns and indexes (migrations
`0123`–`0144`; details
in [The four-date model](#the-four-date-model-sla-basis-and-derived-status-add-four-date-model)):
`project_order` gains the order snapshot (`acceptance_date`, `lead_time_days`,
`expected_completion_date`, `product_dependencies` jsonb);
`project_order_item` and `project_milestone` gain the four dates
(`requested_date`, `committed_date`, `computed_forecast_date`, `actual_date`),
`sla_basis_date`/`sla_basis_source`, `derived_status` and the four
`forecast_override_*` columns; `project_site` gains its four dates,
basis/source, `site_lead_time_days` and `derived_status`; seven-value
derived-status and two-value source CHECKs plus four async indexes back the
filter and the evaluator. All columns nullable with no `DEFAULT`; no backfill
(the evaluator / consumer lazy backfill legacy rows).

`add-project-hierarchy-model` adds three tables and two site columns
(migrations `0145`–`0159`, one DDL statement per file, the DSQL-conformant
constraint pattern — plain `ADD COLUMN` → `ADD CONSTRAINT … NOT VALID` →
`ALTER TABLE ASYNC … VALIDATE CONSTRAINT`): **`project_rollout_group`** (0145;
own PM nullable; project FK), **`project_release`** (0146; `pending |
released` text+CHECK, `released_at`; group FK), **`project_release_site`**
(0147; `UNIQUE (site_id)` — a site is in at most one release; release + site
FKs). **`project_site`** gains `release_state` (0148; text + CHECK
`unreleased | released`, nullable — 0150/0152 the conformant constraint
pattern) and `rollout_group_id` (0149; nullable uuid — 0151/0153 the
conformant FK pattern); **0154** is the re-runnable backfill
(`UPDATE project_site SET release_state = 'released' WHERE release_state IS
NULL` — pre-existing sites start `released`, producing **no** outbox rows and
**no** audit entries; a second run is a no-op); **0155–0159** are the five
`CREATE INDEX ASYNC` statements (group→project, release→group,
release→project, site→release_state, site→rollout_group). `live` and
`changePath` are **never stored** (ADR-0046 — derived at read time). Next free
migration: `0160`.

## Configuration (design › §8)

| Variable | Set by | Purpose |
|---|---|---|
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | Foundation outputs | DSQL connection; user `admin` (ICA-12) |
| `GALAXY_VP_POLICY_STORE_ID` | Identity output | Cedar policy store (**API + command consumer**) |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | Identity outputs | JWT verification; audience = PKCE web client + the M2M client (**API function only**) |
| `IDEMPOTENCY_TABLE_NAME` | Foundation output | shared idempotency table (**API + command consumer**) |
| `EVENT_DEDUPE_TABLE_NAME` | EventHub output | the event-dedupe table (**consumer, on both its queues, and the flowback consumer**, `add-appointment-flowback`) |
| `GALAXY_HUB_PUBLISH_URL` | EventHub output | hub-boundary publish endpoint (API + consumer + evaluator) |
| `PRODUCT_ORDERING_BASE_URL` | ProductOrdering output | the order-context read base URL (fixed — no SSRF; API + consumer) |
| `PARTY_ACCOUNT_BASE_URL` | PartyAccount `ApiEndpoint` output | the customer-reference resolution base URL for `resolveReferenceByExternalId` (fixed — no SSRF; **consumer only**) |
| `GALAXY_M2M_CLIENT_ID` | ComponentIdentities output | the dedicated publisher client (consumed, not provisioned; ADR-0004) |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | Identity output | client-credentials token exchange |
| `COMMAND_QUEUE_URL` | this stack (change #7) | the command consumer's ESM source (**command consumer function only**) |
| `DOCUMENTS_BUCKET_NAME` | this stack (documents bucket output, change #7) | report PDF storage + presign (**API function only**) |
| `REPORT_DOWNLOAD_TTL_SECONDS` | this stack, default `900` (change #7) | the presigned URL TTL (**API function only**) |
| `SCHEDULING_DEFAULTS_PARAMETER` | Orchestration stack (shared parameter) | the platform scheduling-defaults SSM parameter name (default `/galaxy/dev/platform/scheduling-defaults`; **API function + consumer + evaluator**, read-only exact-ARN `ssm:GetParameter`) |
| `SCHEDULING_DEFAULTS_TTL_SECONDS` | this stack, default `30` (`add-four-date-model`) | the scheduling-defaults in-memory cache TTL, capped at 30 s (**API function + consumer + evaluator**) |
| `GALAXY_POLICY_FORCE_FAIL` | **never** (test-only) | fail-closed toggle for unit tests |

The event consumer's env drops **only** the JWT/Cedar/idempotency vars
(`GALAXY_AUTH_ISSUER`, `GALAXY_AUTH_JWKS_URL`, `GALAXY_AUTH_AUDIENCE`,
`GALAXY_VP_POLICY_STORE_ID`, `IDEMPOTENCY_TABLE_NAME`). The **command
consumer** drops only the three JWT vars (`GALAXY_AUTH_ISSUER`,
`GALAXY_AUTH_JWKS_URL`, `GALAXY_AUTH_AUDIENCE` — the queue path verifies no
JWT; the acting context is rebuilt from the envelope's `principal` by a
trusted producer) and keeps `GALAXY_VP_POLICY_STORE_ID` and
`IDEMPOTENCY_TABLE_NAME` (it makes the same Cedar decision and uses the
shared idempotency gateway on every message). The **flowback consumer**
(`add-appointment-flowback`) drops the same five vars as the event consumer
(the queue path has no JWT/Cedar/idempotency step — D11) and has **no**
order/party base URLs (ingestion resolves `projectRef` against
`project_customer_project` in the same cluster — no cross-service read); it
keeps the DSQL connection vars, `EVENT_DEDUPE_TABLE_NAME` (fail-fast at
module load) and the publisher identity vars (`GALAXY_HUB_PUBLISH_URL`,
`GALAXY_M2M_CLIENT_ID`, `GALAXY_AUTH_TOKEN_ENDPOINT`,
`GALAXY_M2M_SECRET_NAME`). The **evaluator** (`add-four-date-model`,
`project_management.evaluator.handler`) keeps the DSQL connection vars, the
publisher identity vars and the two `SCHEDULING_DEFAULTS_*` vars; it drops the
JWT/Cedar/idempotency vars and `EVENT_DEDUPE_TABLE_NAME` (the schedule path has
no JWT, Cedar, idempotency or dedupe step — its role holds no Verified
Permissions, SQS or idempotency-table grant). The event **consumer** also
retains `SCHEDULING_DEFAULTS_PARAMETER` / `SCHEDULING_DEFAULTS_TTL_SECONDS`
for the live at-risk window on recomputation. Secrets:
`galaxy/dev/project-management/m2m-client-secret` (Secrets Manager only — read
at run time by `m2m.py` from **all four** functions with `GetSecretValue`
scoped to the secret path; no secret values in config, logs, responses or step
results; `assert_no_secrets` on every outbox envelope before the row write).
No new secret and no SSM parameter ships with change #7 (the flowback
consumer reuses the delivered PM publisher secret).

`add-project-documents-and-notes` adds **no new environment variables** — the
upload policy is the one SSM parameter
`/galaxy/dev/project-management/document-policy` (schema, TTL, fail-closed
behavior and the RC-PD-1 seed-once custom resource: see
[Documents, notes and required documents](#documents-notes-and-required-documents-add-project-documents-and-notes);
the reader's optional `DOCUMENT_POLICY_PARAMETER` env override is unset in the
stack — the default matches the seeded name exactly). The router role gains a
read-only `ssm:GetParameter` grant scoped to that exact ARN and the
documents-bucket grants extend to `project-documents/*` and
`project-documents-staging/*` (the `project-reports/*` grant is untouched).
`add-four-date-model` adds the two scheduling-defaults env vars
(`SCHEDULING_DEFAULTS_PARAMETER`, `SCHEDULING_DEFAULTS_TTL_SECONDS`) to the
API function, consumer and evaluator; the shared SSM parameter
`/galaxy/<env>/platform/scheduling-defaults` is seeded create-once by the
`Galaxy-dev-Orchestration` stack, and this stack's roles get read-only
`ssm:GetParameter` on its exact ARN. No new secret.

`add-project-hierarchy-model` adds **one new SSM parameter, written by this
stack** (board m-4084, ADR-0045 revision):
`/galaxy/<env>/project-management/api-endpoint` — the project-management API
base URL. The **project-management stack is the sole writer**, writing it from
its own `ApiEndpoint` output; the product-ordering functions are **read-only**
consumers that receive only the parameter **name** via
`PROJECT_MANAGEMENT_BASE_URL_PARAM` and resolve the base URL **at invocation**
through the platform's Parameters mechanism (base URL cached per execution
environment, response never cached), under one least-privilege
`ssm:GetParameter` grant scoped to the parameter ARN **constructed from
account/region context** (never imported from the PM stack). The value is
infrastructure-written configuration — never request- or event-derived (no
SSRF surface) — and there is **no stack-level PO → PM reference** (no CDK
import, no `cdk.Lazy`, no `Fn.importValue`/`exportValue`), which breaks the CDK
`DependencyCycle`. **Stack deploy order is unchanged** (ProductOrdering before
ProjectManagement — the PM stack consumes the PO `ApiEndpoint` output as
`PRODUCT_ORDERING_BASE_URL`); the SSM seam removes the reverse edge instead of
reordering the stacks. Until this stack has deployed and written the
parameter, product-ordering child-order intake fails closed with `503
ProjectManagementUnavailable` (operator gate:
[`docs/runbooks/deploy-dev.md`](../../docs/runbooks/deploy-dev.md) › §3t).

Feature flags: none.

## Run and test locally

From the repo root (installs every workspace member + the dev tooling):

```bash
uv sync --all-packages
```

From this directory:

```bash
uv run pytest -q                          # unit tests (no AWS: fakes + moto)
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src
```

The `add-four-date-model` suites are `tests/test_evaluator.py`,
`tests/test_overrides.py`, `tests/test_four_date_consumer.py`,
`tests/test_four_date_projection.py`, `tests/test_migrations.py` and
`tests/test_reads.py`.

From the repo root: `npm run test` (runs this workspace's pytest among all
workspaces). The contract suite (Schemathesis against
`contracts/openapi/project-management.yaml`), the security suite (real Cedar)
and the real-AWS integration suite live at the repo root:

```bash
uv run --with schemathesis pytest tests/contract/test_project_management_contract.py -q
uv run --with cedarpy pytest tests/security/test_project_management_security.py -q
# documents/notes local integration (fakes + moto; the version race, the
# fail-closed policy legs and the upload→download round-trip):
uv run pytest tests/integration/test_project_documents_local.py -q
# real-AWS integration (run AFTER deploy; needs the dev stack + credentials):
GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_project_management_dev.py -q
# flowback legs (run AFTER the add-appointment-flowback deploy — task 11.1):
GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_appointment_flowback_dev.py -q
```

The release-driven hierarchy unit tests live in this workspace:
`tests/test_hierarchy_groups.py`, `tests/test_hierarchy_releases.py`,
`tests/test_hierarchy_reads.py`, `tests/test_projection_hierarchy.py`,
`tests/test_commands_hierarchy.py`, `tests/test_mcp_manifest.py`.

Deploy/teardown procedure: `docs/runbooks/deploy-dev.md` (§3o, §5 — including
the document upload-policy edit procedure).
Flowback operations (DLQ redrive, `hub_outbox` quarantine):
`docs/runbooks/appointment-flowback.md`.
Demo notes: `docs/demo/add-project-management-core.md`,
`docs/demo/add-project-reporting-and-appointments.md`,
`docs/demo/add-entity-audit-trail.md`,
`docs/demo/add-appointment-flowback.md` and
`docs/demo/add-project-documents-and-notes.md`.

## Links

- Spec delta (#6 core): [`specs/project-management`](../../openspec/changes/archive/2026-12-10-add-project-management-core/specs/project-management/spec.md)
- Spec delta (#7 appointments + reports): [`specs/project-management`](../../openspec/changes/archive/2026-12-11-add-project-reporting-and-appointments/specs/project-management/spec.md)
- Spec delta (audit trail): [`specs/project-management`](../../openspec/changes/archive/2026-12-23-add-entity-audit-trail/specs/project-management/spec.md)
- Spec delta (flowback): [`specs/project-management`](../../openspec/changes/archive/2026-12-28-add-appointment-flowback/specs/project-management/spec.md)
- Spec delta (documents + notes): [`specs/project-management`](../../openspec/changes/archive/2026-12-23-add-project-documents-and-notes/specs/project-management/spec.md) · [`specs/project-portal`](../../openspec/changes/archive/2026-12-23-add-project-documents-and-notes/specs/project-portal/spec.md)
- Spec delta (four-date model): [`specs/project-management`](../../openspec/changes/archive/2026-12-28-add-four-date-model/specs/project-management/spec.md)
- Design (LLD): [`design.md`](../../openspec/changes/archive/2026-12-10-add-project-management-core/design.md) · [`design.md` (#7)](../../openspec/changes/archive/2026-12-11-add-project-reporting-and-appointments/design.md) · [`design.md` (audit)](../../openspec/changes/archive/2026-12-23-add-entity-audit-trail/design.md) · [`design.md` (flowback)](../../openspec/changes/archive/2026-12-28-add-appointment-flowback/design.md) · [`design.md` (documents + notes)](../../openspec/changes/archive/2026-12-23-add-project-documents-and-notes/design.md) · [`design.md` (four-date model)](../../openspec/changes/archive/2026-12-28-add-four-date-model/design.md) · [`design.md` (hierarchy)](../../openspec/changes/archive/2026-12-29-add-project-hierarchy-model/design.md)
- API contract: [`contracts/openapi/project-management.yaml`](../../contracts/openapi/project-management.yaml) (1.5.0 — four dates, SLA basis, derived status, `derivedStatus` filter, forecast-override operations)
- Event contract: [`contracts/asyncapi/project-management.yaml`](../../contracts/asyncapi/project-management.yaml) (1.3.0 — includes `SiteStateChangeEvent` and the expanded `MilestoneStateChangeEvent`)
- Contracts touched by `add-four-date-model`:
  `contracts/openapi/product-ordering.yaml` (1.4.0),
  `contracts/asyncapi/product-ordering.yaml` (1.1.0),
  `contracts/openapi/orchestration.yaml` (1.2.0),
  `contracts/asyncapi/orchestration.yaml` (1.1.0),
  `contracts/openapi/project-management.yaml` (1.5.0),
  `contracts/asyncapi/project-management.yaml` (1.3.0)
- ADR: [`0031 — external appointments are external-system-authoritative`](../../docs/adr/0031-external-appointments-external-system-authoritative.md) · [`0023 — document content via presigned S3 upload`](../../docs/adr/0023-document-content-presigned-s3-upload.md) · [`0039 — shared scheduling defaults`](../../docs/adr/0039-shared-scheduling-defaults-ssm-parameter.md) · [`0040 — shared four-date derivation rules`](../../docs/adr/0040-shared-four-date-derivation-rules.md) · [`0041 — dedicated Cedar action for the committed date`](../../docs/adr/0041-dedicated-cedar-action-for-committed-date.md) · [`0042 — per-component scheduled derived-date evaluation`](../../docs/adr/0042-per-component-scheduled-derived-date-evaluation.md) · [`0043 — jeopardy as OR of reason sources`](../../docs/adr/0043-jeopardy-as-or-of-reason-sources.md) · [`0045 — intake hierarchy reference lookup (sync product-ordering → project-management, SSM config seam)`](../../docs/adr/0045-intake-hierarchy-reference-lookup-sync-project-management.md) · [`0046 — release-driven hierarchy PM tables, derived change path`](../../docs/adr/0046-release-driven-hierarchy-pm-tables-derived-change-path.md)
- Runbook: [`docs/runbooks/deploy-dev.md`](../../docs/runbooks/deploy-dev.md) (§3o — deploy + the document upload-policy edit procedure; §5 — rollback/teardown) · flowback operations: [`docs/runbooks/appointment-flowback.md`](../../docs/runbooks/appointment-flowback.md)
- Demo: [`docs/demo/add-project-management-core.md`](../../docs/demo/add-project-management-core.md) · [`docs/demo/add-project-reporting-and-appointments.md`](../../docs/demo/add-project-reporting-and-appointments.md) · [`docs/demo/add-appointment-flowback.md`](../../docs/demo/add-appointment-flowback.md) · [`docs/demo/add-project-documents-and-notes.md`](../../docs/demo/add-project-documents-and-notes.md) · [`docs/demo/add-project-hierarchy-model.md`](../../docs/demo/add-project-hierarchy-model.md)
- Spec delta (release-driven hierarchy): [`specs/project-management`](../../openspec/changes/archive/2026-12-29-add-project-hierarchy-model/specs/project-management/spec.md)
