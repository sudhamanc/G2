# Spec Delta

## ADDED Requirements

### Requirement: Committed events are published after commit and marked only on success

When a state change and its outbox record commit, the committed event SHALL be published after the transaction commits, in the order the records were written, and the record MUST be marked published only after that publish succeeds. The mark MUST be conditional on the record still being unpublished.

#### Scenario: Committed events publish in write order after commit

- **GIVEN** a handler commits a transaction that writes outbox records with ids `evt-1` and `evt-2`
- **WHEN** the post-commit publish runs
- **THEN** event `evt-2` is not published before event `evt-1`, both are published after the commit, and each record is marked published after its own publish succeeds

#### Scenario: Record is marked published only after a successful publish

- **GIVEN** outbox record `evt-1` is unpublished and its publish succeeds
- **WHEN** the post-commit publish completes for `evt-1`
- **THEN** record `evt-1` carries a non-null `published_at` value, and event `evt-1` is not published a second time

#### Scenario: Failed publish leaves the record unpublished

- **GIVEN** outbox record `evt-1` is unpublished and its publish fails with a downstream error status `503`
- **WHEN** the post-commit publish completes for `evt-1`
- **THEN** record `evt-1` still has no `published_at` value

#### Scenario: Marking is conditional and idempotent

- **GIVEN** outbox record `evt-1` already carries a non-null `published_at` value
- **WHEN** a conditional mark is executed again for `evt-1`
- **THEN** record `evt-1`'s `published_at` value is unchanged and no error is raised

### Requirement: Shared-tail publish and marking failures never fail or roll back the state change

On the ten shared-tail emitters (product-catalog, service-catalog, product-ordering, service-ordering, orchestration, inventory-sync, party-account, billing-bridge, project-management, model-registry), a publish or marking failure MUST NOT raise to the caller, alter the command response, or roll back the committed state change. A publish failure SHALL log a warning (event id, error status or type; never the payload) and increment a publish-failure count metric.

#### Scenario: Publish failure is absorbed and the command succeeds

- **GIVEN** a shared-tail emitter handler commits a state change with outbox record `evt-1` and the publish of event `evt-1` fails with a downstream error status `503`
- **WHEN** the command response is returned
- **THEN** the response is unchanged from the successful-publish case, the state change remains persisted, record `evt-1` remains unpublished, a warning log carries `eventId` `evt-1` and `status` `503` with the request's `correlation_id`, and the publish-failure count metric increases by 1

#### Scenario: Unexpected publish exception is absorbed

- **GIVEN** the publish of event `evt-1` raises an unexpected error of type `RuntimeError`
- **WHEN** the post-commit publish runs
- **THEN** no exception reaches the caller, the state change remains persisted, a warning log carries `eventId` `evt-1` and `error_type` `RuntimeError` and no event payload, and the publish-failure count metric increases by 1

#### Scenario: Marking failure is absorbed and the record stays unpublished

- **GIVEN** the publish of event `evt-1` succeeds but the conditional mark fails because the data store rejects the update or the connection drops
- **WHEN** the post-commit publish completes
- **THEN** no exception reaches the caller, the state change remains persisted, record `evt-1` has no `published_at` value, and a warning log carries `eventId` `evt-1`

#### Scenario: One failing row does not block later rows

- **GIVEN** a transaction commits outbox records `evt-1`, `evt-2` and `evt-3`, and the publish of event `evt-2` fails
- **WHEN** the post-commit publish runs
- **THEN** events `evt-1` and `evt-3` are published and their records are marked published, and record `evt-2` remains unpublished

#### Scenario: Missing publisher skips without a failure metric

- **GIVEN** no publisher is configured for the emitting component
- **WHEN** the post-commit publish runs for record `evt-1`
- **THEN** the row is skipped with a warning log carrying `eventId` `evt-1`, no publish is attempted, the publish-failure count metric is not incremented, and record `evt-1` remains unpublished for the recovery sweep

### Requirement: Unpublished records are recovered by the scheduled sweep

A record that remains unpublished after the post-commit publish (publish failed, marking failed, or no publisher configured) SHALL be republished by the scheduled recovery sweep with the same event id and envelope as the committed record. Delivery is at-least-once; the sweep MUST NOT republish a record already marked published, and the publish tail MUST NOT add its own duplicate-suppression layer.

#### Scenario: Sweep republishes a record left unpublished by a failed publish

- **GIVEN** outbox record `evt-1` was committed and its immediate publish failed, leaving it unpublished
- **WHEN** the scheduled recovery sweep runs in a later cycle
- **THEN** event `evt-1` is published to the hub with event id `evt-1` and the same envelope as the committed record, and record `evt-1` is marked published after the sweep's publish succeeds

#### Scenario: Sweep ignores records already marked published

- **GIVEN** record `evt-1` was published and marked published by the post-commit publish
- **WHEN** the scheduled recovery sweep runs
- **THEN** record `evt-1` is not republished and its `published_at` value is unchanged

#### Scenario: Publisher and sweep race keeps a single published marker

- **GIVEN** record `evt-1` is unpublished and both the post-commit publish and the recovery sweep publish event `evt-1`
- **WHEN** both conditional marks for `evt-1` execute
- **THEN** both deliveries carry the same event id `evt-1`, record `evt-1` carries a single `published_at` value, and no error is raised

### Requirement: Consumers apply a republished event at most once

Every consumer of an event published by the tail MUST deduplicate on the event id: a redelivery produced by a sweep republish or a repeated publish MUST NOT apply the consumer's effect a second time.

#### Scenario: Republished event carries the original event id

- **GIVEN** outbox record `evt-1` was committed and its envelope and payload both carry event id `evt-1`
- **WHEN** event `evt-1` is published by the post-commit publish and later republished by the recovery sweep
- **THEN** both deliveries carry event id `evt-1`, equal to the outbox record id

#### Scenario: Sweep republish of an already-applied event has no double effect

- **GIVEN** consumer C applied event `evt-1` and updated its projection once
- **WHEN** the recovery sweep republishes event `evt-1`
- **THEN** C recognizes event id `evt-1`, skips reprocessing, and C's projection is unchanged

### Requirement: The ten shared-tail emitters use the same publish-tail contract

Each of the ten shared-tail emitters MUST exhibit the same post-commit publish-tail behavior: publish ordering, conditional marking, failure absorption, publish-failure count metric and warning log fields (event id, error status or type; never the payload). Integration-hub's appointment-notification ingress publishes outside the shared tail (retryable 503 on publish failure; acceptance stands; sweep recovers) and is not bound by this contract.

#### Scenario: Publish failures in two shared-tail emitters produce the same observable outcome

- **GIVEN** two of the ten shared-tail emitters (for example product-ordering and orchestration) each commit one outbox record and both publishes fail with the same downstream error status `503`
- **WHEN** each emitter's post-commit publish runs
- **THEN** both log a warning carrying `eventId` and `status` `503`, both increment the publish-failure count metric by 1, and both records remain unpublished

#### Scenario: Publish failure in orchestration emits the publish-failure count metric

- **GIVEN** orchestration commits outbox record `evt-9` and the publish of event `evt-9` fails
- **WHEN** the post-commit publish runs
- **THEN** the publish-failure count metric increases by 1 and record `evt-9` remains unpublished for the recovery sweep
