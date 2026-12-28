# Spec Delta

## ADDED Requirements

### Requirement: Appointment notifications are received and authenticated from registered systems

The hub SHALL receive inbound appointment scheduling notifications from registered systems at a per-system inbound notification endpoint and MUST verify each delivery's authentication with the same signature or token rules as its callback receivers. It SHALL respond with an accepted status once the notification is authenticated, mapped and published.

#### Scenario: Endpoint accepts a signed notification

- **GIVEN** a registered system `ext-sched` with an appointment notification operation and an active mapping to the appointment shape
- **WHEN** the system delivers a correctly authenticated appointment-create notification with external reference `ext-appt-1`, project reference `proj-1`, site reference `site-a` and a time window
- **THEN** the endpoint responds with an accepted status

### Requirement: Accepted appointment notifications are published as one event

The hub SHALL map each accepted notification to the TMF646 appointment shape through the active mapping of that system's appointment notification operation and SHALL publish exactly one event per accepted notification — an `AppointmentCreateEvent` or `AppointmentStateChangeEvent` as signalled — with the hub as source and the system id, external appointment reference and correlation id as extensions.

#### Scenario: Booked appointment notification is published as one event

- **GIVEN** a registered system `ext-sched` with an appointment notification operation and an active mapping to the appointment shape
- **WHEN** the system delivers a correctly authenticated appointment-create notification with external reference `ext-appt-1`
- **THEN** exactly one event is published with event type `AppointmentCreateEvent`, the hub as source, payload carrying the mapped appointment, and extensions `systemid` `ext-sched`, `externalid` `ext-appt-1` and the delivery's correlation id

#### Scenario: Reschedule notification is published as a state-change event

- **GIVEN** the registered system `ext-sched` with an active mapping
- **WHEN** the system delivers a correctly authenticated appointment-update notification reporting a new time window for external reference `ext-appt-1`
- **THEN** exactly one event is published with event type `AppointmentStateChangeEvent`, the hub as source, and the mapped payload carrying the new time window and external reference `ext-appt-1`

#### Scenario: Mapping update takes effect without redeploy

- **GIVEN** an active mapping that drops the site reference from the published payload
- **WHEN** an integration engineer activates a new mapping version that keeps the site reference, and the system then delivers a booking notification
- **THEN** the published event's appointment payload carries the site reference, with no deployment performed

### Requirement: Invalid appointment notifications are rejected without publishing

The hub MUST reject a notification delivered for an unregistered system id, and MUST reject a correctly authenticated notification whose payload does not satisfy the active mapping with a 4xx TMF-shaped error; neither rejection SHALL publish an event, and mapping-failure rejections SHALL be stored for audit. Re-delivery of an identical notification (same system id, external reference and notification identity) MUST NOT result in a second published event.

#### Scenario: Re-delivered notification is not published twice

- **GIVEN** a notification for external reference `ext-appt-1` was accepted and published
- **WHEN** the system re-delivers the identical notification with the same external reference and notification identity
- **THEN** the re-delivery is acknowledged without publishing a second event

#### Scenario: Notification from an unregistered system is rejected

- **WHEN** an appointment notification arrives for a system id that is not registered
- **THEN** the response rejects it with 404 and a TMF-shaped error body, no event is published, and the rejection is logged with its correlation id

#### Scenario: Unsigned notification is rejected

- **WHEN** an appointment notification arrives without a valid signature or token
- **THEN** the response rejects it with an error status, no mapping is applied, no event is published, and the rejection is logged with its correlation id

#### Scenario: Payload failing the active mapping is rejected and audited

- **GIVEN** a registered operation with an active mapping requiring a time window
- **WHEN** a correctly authenticated notification arrives whose payload has no time window
- **THEN** the response rejects it with a 4xx TMF-shaped error, no event is published, and the rejection is recorded for audit with the notification and its correlation id