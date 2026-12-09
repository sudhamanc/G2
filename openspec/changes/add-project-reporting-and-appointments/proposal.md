# Proposal

## Why

Roadmap #6 delivered the project-management core (projects, sites, milestones, RAID, tasks, milestone jeopardy), but two things the customer project manager persona needs are still missing: scheduled site visits (appointments) and a way to tell the story of a project to stakeholders (exportable status reports). Without them the Portal track (#20–23) has no appointment or report APIs to build on, and the planned-baseline "status reports" requirement stays undelivered.

## What Changes

- Deliver **appointments (TMF646)** in the `project-management` component: a TMF630-conformant `appointment` resource tied to a customer project and optionally one of its sites, with participants, place, a required time window and a category. Book (create), reschedule (change the time window while the appointment is not yet confirmed), confirm, complete, fail and cancel, following the TMF646 lifecycle (`initialized → confirmed → completed | failed`, cancellable before completion). Commands are idempotent under `Idempotency-Key`; validation errors, state conflicts and forbidden access use the TMF `Error` shape.
- Deliver **project jeopardy roll-up**: a project-level jeopardy view aggregated from the milestone-level jeopardy delivered by #6 — every milestone in jeopardy with its reason, grouped by site — updated from milestone jeopardy transitions without manual curation, and included in generated reports.
- Deliver **exportable status reports**: extend the planned-baseline "Status reports are generated from live data" requirement to delivered behavior — an on-demand report per project covering project health, per-site progress, milestones, the jeopardy roll-up, open RAID items and upcoming appointments, each generation recorded with a timestamp and exportable as a downloadable document.
- Publish two new events in the platform convention: `AppointmentCreateEvent` and `AppointmentStateChangeEvent` (type `galaxy.project-management.<EventType>`), committed in the same transaction as the change.
- Appointments and reports are subject to the same assigned-customer scoping as projects (the scoping requirement is extended to name them).

## Capabilities

### New Capabilities

(none — appointments and reports are sub-resources of the customer-project domain; the roadmap assigns this change to the existing `project-management` capability, and a separate `appointments` capability would split one component's behavior across two spec folders for no benefit)

### Modified Capabilities

- `project-management`: add appointment booking/rescheduling/lifecycle (TMF646) and appointment events; add the project-level jeopardy roll-up; extend the planned-baseline status-report requirement to delivered, exportable behavior including the jeopardy roll-up and upcoming appointments; extend the assigned-customer scoping requirement to name appointments.

**Stacking note:** dependency `add-project-management-core` (#6) is delivered but **not yet archived**, so its delta lives in `openspec/changes/add-project-management-core/specs/project-management/spec.md`. This delta is written to stack cleanly on top of #6's delta: all ADDED requirements use names that exist in neither the main spec nor #6's delta; the MODIFIED status-report requirement targets a main-spec requirement #6 did not touch; the MODIFIED scoping requirement restates #6's delivered version and only extends its resource list. Archive #6 before this change.

## Impact

- **TMF APIs:** TMF646 (Appointment resource, v4 shape: `validFor` time period, `relatedParty`, `relatedPlace`, `relatedEntity`, `category`, `status` enum `initialized | confirmed | cancelled | completed | failed`), TMF630 REST conventions for the new `appointment` resource and report endpoints under the project-management base path, TMF688 hub/listener for the two new events. TMF622/TMF701/TMF697 references from #6 are unchanged.
- **Contracts:** extend `contracts/openapi/project-management/` with the appointment resource and the report generation/retrieval/export endpoints; extend `contracts/asyncapi/project-management.yaml` with `AppointmentCreateEvent` and `AppointmentStateChangeEvent`.
- **Events:** publishes `galaxy.project-management.AppointmentCreateEvent` and `galaxy.project-management.AppointmentStateChangeEvent` via the transactional outbox; consumes no new upstream events (the jeopardy roll-up aggregates the milestone jeopardy #6 already consumes).
- **Data:** new appointment and status-report records in the project-management domain store; consumer/command idempotency on event id and `Idempotency-Key`.
- **UIs:** none in this change — Portal appointment and report screens are roadmap #22–23; this change delivers the APIs and live events they build on.
- **Agents/MCP tools:** none yet; the project-status agent (#13) wraps these APIs later.
- **Simulators:** none new.

## Out of scope

- Project Portal screens for appointments, jeopardy/RAID triage and reports — roadmap #22–23.
- The project-status agent and its MCP tools — roadmap #13.
- External calendar-system integration (calendar invites, two-way sync with a vendor calendar) and appointment notifications (email/SMS) — not implied by the roadmap line.
- Owning site or customer data — those stay in their sources of truth (simulated); this component references them only.

## Assumptions

- Appointments are managed by this component itself (no external scheduling system is integrated in this change); "booked" means created and confirmed within this component.
- Rescheduling (changing the time window, place or participants) is allowed only while the appointment is `initialized`; once `confirmed` the window is fixed and a change requires cancel-and-rebook. TMF646 does not forbid patching a confirmed appointment, so this is a Galaxy behavior decision for a testable state machine.
- The jeopardy roll-up aggregates the milestone-level jeopardy delivered by #6; it introduces no new jeopardy signal. Site-level grouping uses the site the underlying milestone/order is tied to.
- The report export format (downloadable document type) is a design decision; the spec only requires that an export is offered and is a document download.
- Each report generation is recorded as a report instance with its generation timestamp; generating again produces a new instance rather than mutating an old one.

## Demo story

A viewer books a site-visit appointment for a project's site — participants, place and time window — and watches it appear in the project view; reschedules it while it is still `initialized`, then confirms it; a second attempt to reschedule after confirmation is cleanly refused with a state-conflict error. Then, for a project with a milestone in jeopardy, the viewer generates a status report: it shows the per-site progress, the jeopardy roll-up naming the at-risk milestone and its reason, open RAID items and the upcoming appointment — and exports it as a downloadable document. A PM not assigned to the customer gets a forbidden response on both the appointment and the report — the scoping story again, in one click.
