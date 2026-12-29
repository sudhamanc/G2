# Spec Delta

## ADDED Requirements

### Requirement: Externally scheduled appointments flow back into the single appointment view

The component SHALL ingest appointment notifications published by the integration hub and maintain one appointment record per external appointment, matched by external system id and external reference, tied to the referenced project and optionally its site, with a source attribution naming the system and reference. Externally sourced appointments SHALL appear in the same appointment list as natively booked ones, under the same scoping, without re-entry; application SHALL be idempotent.

#### Scenario: Externally booked appointment appears in the project's appointment list

- **GIVEN** an external system `ext-sched` published an appointment-create notification for project `proj-1`, site `site-a`, with participants `eng-1` (role: field engineer), place `site-a`, category `siteSurvey` and a time window `2027-02-10T09:00Z` to `2027-02-10T11:00Z`, and its external reference is `ext-appt-1`
- **WHEN** a caller lists appointments for project `proj-1` and site `site-a`
- **THEN** the response is 200 and includes the appointment with the time window, participants, place and category from the notification, source attribution naming `ext-sched` and `ext-appt-1`, and `X-Total-Count` and `X-Result-Count` headers counting it with the other appointments

#### Scenario: Redelivered notification does not duplicate the appointment

- **GIVEN** an externally sourced appointment for `proj-1` created from a notification with external reference `ext-appt-1` from system `ext-sched`
- **WHEN** the same notification (same system id and external reference, same state) is delivered again
- **THEN** exactly one appointment for `ext-appt-1` exists for `proj-1` and its state and time window are unchanged

#### Scenario: Unassigned project manager cannot see the external appointment

- **GIVEN** project `proj-1` has an externally sourced appointment and `pm-9` is not assigned to `proj-1`'s customer
- **WHEN** `pm-9` requests the appointments of `proj-1`
- **THEN** the response is 403 with a TMF `Error` body and no appointment data is returned

### Requirement: Unresolvable flowback notifications are rejected and audited

A flowback notification whose project reference cannot be resolved to a known customer project MUST NOT create an appointment. The component SHALL reject it with a 4xx TMF-shaped error carrying non-empty `code` and `reason` and store the rejection for audit with its correlation id.

#### Scenario: Notification for an unknown project is rejected and audited

- **WHEN** a notification arrives for project reference `proj-unknown`, which does not exist
- **THEN** the notification is rejected with a 4xx TMF-shaped error carrying non-empty `code` and `reason`, the rejection is stored for audit with its correlation id, and no appointment is created

### Requirement: External appointment lifecycle changes update the single view

The component SHALL apply externally sourced reschedules (time window, place or participants) and state changes across the TMF646 states `initialized`, `confirmed`, `completed`, `failed` and `cancelled` to the existing appointment record. Applied changes SHALL be visible to subsequent reads without manual refresh. A notification carrying a state transition the record does not allow SHALL NOT change the record and SHALL be recorded as a rejected flowback with a reason.

#### Scenario: External reschedule is visible without re-entry

- **GIVEN** an externally sourced appointment of `proj-1` with time window `2027-02-10T09:00Z` to `2027-02-10T11:00Z` in state `confirmed`
- **WHEN** a reschedule notification from the external system changes the time window to `2027-02-12T09:00Z` to `2027-02-12T11:00Z`
- **THEN** the appointment record shows the new time window and a subsequent list of `proj-1` appointments returns the new time window

#### Scenario: External completion flows back

- **GIVEN** an externally sourced appointment of `proj-1` in state `confirmed`
- **WHEN** the external system reports the appointment as completed
- **THEN** the record reports state `completed` with a completion timestamp in subsequent reads

#### Scenario: External cancellation removes it from upcoming appointments

- **GIVEN** an externally sourced appointment of `proj-1` in state `confirmed`
- **WHEN** the external system reports the appointment as cancelled
- **THEN** the record reports state `cancelled` with a cancellation timestamp and it no longer appears as an upcoming appointment in the project view

#### Scenario: Backward state transition is refused and recorded

- **GIVEN** an externally sourced appointment of `proj-1` in state `completed`
- **WHEN** a notification reports the appointment as `confirmed` again
- **THEN** the record remains `completed` and the notification is recorded as a rejected flowback with a reason

### Requirement: External lifecycle changes are announced as events

Each applied external appointment change SHALL publish exactly one event under the project-management source: an `AppointmentCreateEvent` when the appointment is first ingested and not yet announced, and one `AppointmentStateChangeEvent` per applied state change — appointment id as subject, populated `correlationid`, payload reporting the new state — committed in the same transaction as the record update. A rejected flowback SHALL NOT publish an event.

#### Scenario: External completion publishes a state-change event

- **GIVEN** an externally sourced appointment of `proj-1` in state `confirmed`
- **WHEN** the external system reports the appointment as completed and the change is applied
- **THEN** exactly one `AppointmentStateChangeEvent` is published with the appointment id as subject and a payload reporting `completed`

#### Scenario: First ingestion publishes a create event once

- **GIVEN** an external appointment for `proj-1` is ingested for the first time
- **WHEN** the create notification is applied
- **THEN** exactly one `AppointmentCreateEvent` is published for that appointment, and re-applying the same notification publishes none

#### Scenario: Rejected flowback publishes nothing

- **GIVEN** an externally sourced appointment of `proj-1` in state `completed`
- **WHEN** a notification reporting `confirmed` is recorded as a rejected flowback
- **THEN** no appointment event is published

### Requirement: Native mutations of externally sourced appointments are refused

The component SHALL refuse every native mutation of an externally sourced appointment in any state, including cancellation, which is a status patch: a 409 response carrying a TMF `Error` with `code` `409`, `reason` `StateConflict` and a `message` naming the external system id and reference. The record MUST stay unchanged and no appointment event MUST be published. Native appointments SHALL keep the delivered rules unchanged.

#### Scenario: Native PATCH of an externally sourced appointment is refused

- **GIVEN** an externally sourced appointment of `proj-1` with source attribution naming system `ext-sched` and external reference `ext-appt-1`, in state `confirmed` with time window `2027-02-10T09:00Z` to `2027-02-10T11:00Z`, and an authorized caller assigned to the project's customer
- **WHEN** the appointment is patched with a new time window `2027-02-12T09:00Z` to `2027-02-12T11:00Z`
- **THEN** the response is 409 with a TMF `Error` body carrying `code` `409`, `reason` `StateConflict` and a `message` naming `ext-sched` and `ext-appt-1`, the appointment's time window, state and source attribution are unchanged, and no appointment event is published

#### Scenario: Native cancellation of an externally sourced appointment is refused

- **GIVEN** an externally sourced appointment of `proj-1` in state `confirmed`
- **WHEN** the appointment is patched to state `cancelled`
- **THEN** the response is 409 with a TMF `Error` body carrying `code` `409` and `reason` `StateConflict`, the appointment remains `confirmed` with no cancellation timestamp, and no appointment event is published

#### Scenario: Same native mutation on a natively sourced appointment succeeds

- **GIVEN** a natively sourced appointment of `proj-1` in state `initialized` with time window `2027-02-10T09:00Z` to `2027-02-10T11:00Z`
- **WHEN** the appointment is patched with a new time window `2027-02-12T09:00Z` to `2027-02-12T11:00Z`
- **THEN** the response is 200, the appointment shows the new time window, and its state remains `initialized`