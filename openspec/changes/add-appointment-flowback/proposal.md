# Proposal

## Why

OM-PM-51 (requirements baseline §8.6): technical scheduling happens either natively in the PM module or in an external fulfillment tool, and externally scheduled appointment status MUST flow back as events for a single PM view. Appointments (TMF646) were delivered natively by `2026-12-11-add-project-reporting-and-appointments`, but an appointment booked in an external fulfillment tool today never reaches Galaxy — the customer project manager would have to re-enter it, and the "single view" would silently miss everything scheduled outside the platform.

## What Changes

- **Integration hub — inbound appointment notifications:** a registered system can deliver appointment scheduling notifications (booked, rescheduled, state change) to a per-system inbound notification endpoint. The hub authenticates the delivery (same callback authentication rules as delivered), maps the system payload to the TMF646 appointment shape through the system's **active** mapping (no redeploy), and publishes exactly one platform event per notification — a TMF646 `AppointmentCreateEvent` or `AppointmentStateChangeEvent` with the hub as the event `source` — carrying the mapped appointment, the system id, the external appointment reference and the correlation id. Duplicates, unregistered systems and payloads failing the mapping are handled observably (no double publish, 404, 4xx + audit).
- **Project management — external appointments in the single view:** the component consumes those hub events and creates or updates an appointment record per external appointment, matched by (system id, external reference) and tied to the referenced customer project and optionally site. Externally scheduled appointments appear in the **same** project/site-filtered appointment list as natively booked ones, with source attribution, **without re-entry**; downstream reschedules and lifecycle changes (reschedule window, confirm, complete, fail, cancel) flow back and update the record; external lifecycle transitions are announced as `AppointmentCreateEvent` / `AppointmentStateChangeEvent` under the project-management source so live views and downstream consumers see them without refresh. Existing assigned-customer scoping applies unchanged.
- **Strictly additive:** every requirement in both deltas is ADDED. No delivered appointment, lifecycle, event or hub requirement is modified or removed; natively booked appointment behavior is unchanged.

## Capabilities

### New Capabilities

(none — the flowback leg extends the delivered appointment domain and the delivered hub inbound path; no new durable behavior boundary is introduced)

### Modified Capabilities

- `project-management`: add the flowback leg — externally scheduled appointments are ingested from hub events into the single appointment view (create/update, idempotent redelivery, unknown references rejected and audited, external lifecycle changes flow back and are announced). All ADDED requirements; the delivered appointment booking, lifecycle and event requirements are untouched.
- `integration-hub`: add inbound appointment notification handling — receive, authenticate, map and publish one event per notification, with idempotent redelivery, unregistered-system rejection and mapping-failure rejection. All ADDED requirements; the delivered registry, transports, mappings and callback requirements are untouched.

**Stacking note (parallel wave):** the project-management cluster is running concurrently (changes #15, #16, #18). Both deltas use only new requirement names that exist in neither the main specs nor the other in-flight deltas, and add scenarios only to new requirements — they cannot conflict with MODIFIED/REMOVE work in the cluster.

## Impact

- **TMF APIs:** TMF646 (Appointment, delivered v4 shape; the external notification maps **into** this resource — no new TMF resource), TMF630 REST conventions (the appointment list/get endpoints now serve both sources; no new endpoint), TMF688 hub/listener (project-management listens for the two hub-sourced event types).
- **Contracts:** extend `contracts/openapi/integration-hub/` with the per-system inbound appointment notification operation; extend `contracts/asyncapi/integration-hub.yaml` with the hub-sourced `AppointmentCreateEvent` / `AppointmentStateChangeEvent` channels (envelope `type = galaxy.integration-hub.<EventType>`, source `galaxy.integration-hub`). The project-management async contract gains no new event name — it reuses the delivered `AppointmentCreateEvent` / `AppointmentStateChangeEvent`.
- **Events:** hub publishes the two event types with `source = galaxy.integration-hub` plus extensions `systemid`, `externalid`, `correlationid`; project-management consumes them (idempotent on event id, per platform convention) and its own published events keep `source = galaxy.project-management`.
- **Data:** appointment records gain a source attribution (native vs external system id + external reference); hub stores inbound notifications for audit (same pattern as delivered callback audit). No new domain entities beyond the source marker.
- **UIs:** none changed — the Project Portal already lists appointments for a project; externally sourced appointments appear there automatically through the same API. Studio needs no new screen.
- **Agents/MCP tools:** none in this change; the project-status agent can later surface external appointments through the existing appointment tools.
- **Simulators:** no new simulator and no simulator requirement — per the roadmap assumption, the existing Cosmos simulator's configurable behavior is the demonstration mechanism for the external fulfillment tool.

## Out of scope

- Native-side edits (PATCH/cancel) of externally sourced appointments — the external system is authoritative for its own appointments; whether the native API accepts or refuses mutations of them is a design decision, and the lifecycle patch rules for natively booked appointments are unchanged.
- Outbound scheduling (Galaxy → external tool book requests) and two-way calendar sync — the requirement is the flowback leg (OM-PM-51); pushing Galaxy-booked appointments into the external tool is not implied.
- Polling-based reconciliation of missed notifications, and jeopardy/fallout treatment of appointments — flowback is push-based per OM-PM-51; appointment state does not feed the order jeopardy roll-up.
- Calendar invites, appointment notifications (email/SMS — roadmap change 17), and the hierarchy/release model (roadmap change 4).
- Modifying or removing any delivered project-management or integration-hub requirement (parallel-wave constraint).

## Assumptions

- The external fulfillment tool is an already-registered system (e.g. Cosmos, kind `fulfillment`) whose inbound notification operation is declared in its registry entry with an active mapping; no registry model change is needed.
- The external notification identifies the target project (and optionally site) with references resolvable in Galaxy; an appointment that cannot be tied to a known project/site is rejected and stored for audit, never silently created.
- One external appointment maps to at most one Galaxy appointment record; re-matching a notification to the same (system id, external reference) updates that record rather than creating a second one.
- The hub publishes external notifications under the TMF646 event names `AppointmentCreateEvent` / `AppointmentStateChangeEvent` with the hub as `source` — event names stay TMF-conformant while the envelope source disambiguates them from project-management's own events (recorded as a board decision for downstream challenge).
- Per the roadmap assumption, simulators are a demonstration mechanism, not a requirement; the specs describe platform integration behavior only.
- The delivered Project Portal appointment list is the "single PM view"; no new UI requirement is introduced.

## Demo story

A viewer registers (or reuses) the external fulfillment simulator, and an appointment is scheduled there — booked against a project's site with participants and a time window. Without any re-entry in Galaxy, the appointment appears in the customer project manager's appointment view for that project, tagged as externally scheduled; the field crew then reschedules the window and completes the visit in the external tool, and the PM's view updates live through the flowback events. A duplicate delivery, a notification for an unknown project, and a PM not assigned to the customer are each cleanly refused — one view, one source of truth, no double entry.