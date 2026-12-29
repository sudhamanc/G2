# py-common Specification

## Purpose

Defines the observable contract of the shared Python library (`galaxy_common`) that every Galaxy component is built on: correlation-aware structured logging, TMF base resource and error models, optimistic-concurrency data access, transactional outbox events in the TMF688/CloudEvents envelope, idempotent command handling, and secret hygiene — as demonstrated by a sample handler and proven by library contract tests.

## Requirements

### Requirement: Correlation-aware structured logging

Every log record emitted by a handler built on the library MUST be a structured JSON record carrying a `correlation_id` field. The correlation id SHALL be taken from the inbound `X-Correlation-Id` header when present, and generated when absent; the same id MUST be returned to the caller in the `X-Correlation-Id` response header.

#### Scenario: Inbound correlation id is inherited and echoed

- **WHEN** a request carrying `X-Correlation-Id: corr-abc-123` is handled by a handler built on the library
- **THEN** every log record the handler emits carries `correlation_id` equal to `corr-abc-123`, and the response carries the header `X-Correlation-Id: corr-abc-123`

#### Scenario: Missing correlation id is generated

- **WHEN** a request without an `X-Correlation-Id` header is handled
- **THEN** the handler generates a non-empty correlation id, every log record carries it, and the response returns it in the `X-Correlation-Id` header

#### Scenario: Log records are machine-parseable

- **WHEN** a handler built on the library emits log records during request handling
- **THEN** each record parses as JSON and contains at least the fields `correlation_id`, `level` and `message`

### Requirement: Correlation propagates across asynchronous boundaries

Events published through the library and asynchronous invocations made through the library MUST carry the correlation id of the originating request, so a trace can follow one order across components.

#### Scenario: Published event carries the originating correlation id

- **GIVEN** a handler processing a request with correlation id `corr-abc-123` writes an event to the outbox
- **WHEN** the event is published
- **THEN** the published envelope's `correlationid` extension equals `corr-abc-123`

#### Scenario: Asynchronous invocation carries the correlation id

- **GIVEN** a handler with correlation id `corr-abc-123` triggers an asynchronous invocation through the library
- **WHEN** the invoked handler processes the work
- **THEN** its log records carry `correlation_id` equal to `corr-abc-123`

### Requirement: TMF base resource shape

Resources serialized through the library MUST carry the fields `id`, `href` and `@type`, and MUST carry `@baseType` and `@schemaLocation` when the resource is polymorphic (TMF630 conventions).

#### Scenario: Resource serialization includes identity fields

- **WHEN** a resource created through the library is serialized to JSON
- **THEN** the result contains non-empty `id`, `href` and `@type` fields

#### Scenario: Polymorphic resource carries base-type fields

- **WHEN** a polymorphic resource is serialized
- **THEN** the result additionally contains `@baseType` naming the base resource type and a non-empty `@schemaLocation`

### Requirement: TMF error model with standard status mapping

Errors surfaced through the library MUST use the TMF error shape with required fields `code` and `reason`, and optional `message`, `status`, `referenceError` and `@type`. The library SHALL map failure kinds to statuses as follows: input validation failures to 400, authentication failures to 401, authorization failures to 403, missing resources to 404, state conflicts to 409, and downstream unavailability or timeout to 503.

#### Scenario: Validation failure maps to 400

- **WHEN** a handler built on the library rejects a request whose input fails validation
- **THEN** the response has status 400 and a JSON body whose `code` and `reason` fields are non-empty

#### Scenario: Downstream timeout maps to 503

- **GIVEN** a handler calls a downstream system through the library and the call times out
- **WHEN** the handler surfaces the failure
- **THEN** the response has status 503 and a TMF-shaped body with non-empty `code` and `reason`

#### Scenario: State conflict maps to 409

- **WHEN** a handler rejects an operation that conflicts with the current state of the resource (for example cancelling an order in a final state)
- **THEN** the response has status 409 and a TMF-shaped body with non-empty `code` and `reason`

### Requirement: Unexpected failures are contained as TMF-shaped 500

Any exception not explicitly mapped by a handler MUST be caught at the library boundary and surfaced as a TMF-shaped 500 response with a generic message; internal details (stack traces, exception text, configuration values) MUST NOT appear in the response body. The failure MUST still be logged with its correlation id for diagnosis.

#### Scenario: Unexpected exception yields a contract-shaped 500

- **GIVEN** a handler built on the library raises an unexpected exception during a request
- **WHEN** the request is answered
- **THEN** the response has status 500 and a JSON body with non-empty `code` and `reason` and no stack trace or internal detail, and the error is logged with the request's `correlation_id`

#### Scenario: Contained failure does not break the declared response set

- **GIVEN** a handler's contract declares only success and mapped error responses
- **WHEN** an unexpected exception occurs
- **THEN** the answered response still matches the contract's declared 500 error shape

### Requirement: Data access retries serialization conflicts with bounded jittered backoff

Transactions against the domain data store performed through the library MUST be retried automatically when the store reports a serialization conflict, with a randomized (jittered) backoff, up to a bounded attempt count. If conflicts persist beyond the bound, the operation MUST fail with a TMF-shaped 503 error rather than retrying forever.

#### Scenario: Transient conflict is retried and succeeds

- **GIVEN** a transaction's first attempt is made to fail with a serialization conflict
- **WHEN** the same transaction is run through the library
- **THEN** the library retries it and the operation completes successfully, and the retry count stays within the bound

#### Scenario: Persistent conflict fails with a TMF-shaped error

- **GIVEN** every attempt of a transaction is made to fail with a serialization conflict
- **WHEN** the transaction is run through the library
- **THEN** it fails after the bounded attempt count with a TMF-shaped 503 error whose `code` and `reason` are non-empty, and the total elapsed time reflects a randomized backoff rather than an immediate retry storm

#### Scenario: Retries are bounded in count

- **WHEN** a conflicting transaction is retried
- **THEN** the number of attempts never exceeds the library's configured bound

### Requirement: State change and event commit atomically via the outbox

When a handler built on the library changes a resource's state and records an event for it, the state change and the event's outbox record MUST commit in one transaction: neither exists without the other. If the transaction fails, no outbox record exists; if it commits, both exist.

#### Scenario: Committed transaction leaves both state change and outbox row

- **WHEN** a handler commits a transaction that changes a resource's state and writes its event to the outbox
- **THEN** the domain data store contains the updated state and exactly one unpublished outbox record for that event

#### Scenario: Failed transaction leaves no orphan event

- **GIVEN** a transaction that changes state and writes an outbox record is made to fail before commit
- **WHEN** the failure is observed
- **THEN** the domain data store contains neither the state change nor any outbox record for it

### Requirement: Event envelope follows the platform event convention

Events published through the library MUST be wrapped in a CloudEvents 1.0 envelope whose `type` is `galaxy.<component>.<TmfEventType>` (for example `galaxy.product-ordering.ProductOrderStateChangeEvent`), whose `source` identifies the publishing component, whose `subject` is the affected resource id, and which carries the extensions `correlationid` and `orderid`. The event payload MUST include `eventId`, `eventTime`, `eventType` and `correlationId`.

#### Scenario: Published envelope carries required fields and extensions

- **WHEN** a state-change event for product order `po-1` in component `product-ordering` is published through the library
- **THEN** the envelope has `type` equal to `galaxy.product-ordering.ProductOrderStateChangeEvent`, `subject` equal to `po-1`, a non-empty `source`, and extensions `correlationid` and `orderid` populated with the request's correlation id and the order id

#### Scenario: Event payload carries TMF event fields

- **WHEN** an event is published through the library
- **THEN** its payload contains non-empty `eventId`, `eventTime`, `eventType` and `correlationId`

### Requirement: Duplicate commands return the original result

A command handled through the library and keyed by an `Idempotency-Key` header or a natural key SHALL execute its side effects at most once per key. A duplicate submission with the same key MUST receive the original result — same status and same body — without repeating the side effects.

#### Scenario: Sequential duplicate returns the original result

- **GIVEN** a command with idempotency key `key-1` has been processed successfully
- **WHEN** the same command is submitted again with key `key-1`
- **THEN** the second submission receives the same status and body as the first, and the side effect (for example the persisted record) exists exactly once

#### Scenario: Concurrent duplicates execute once

- **GIVEN** two identical commands with the same idempotency key arrive concurrently
- **WHEN** both are processed
- **THEN** exactly one execution of the side effect occurs and both submissions receive the same original result

#### Scenario: Natural key acts as the idempotency key

- **GIVEN** a command carries a natural key (for example an external order id) and no `Idempotency-Key` header
- **WHEN** the same command is submitted twice with the same natural key
- **THEN** the second submission returns the original result and the side effect exists exactly once

#### Scenario: Different keys are independent

- **GIVEN** two commands with different idempotency keys carry the same payload
- **WHEN** both are processed
- **THEN** each executes its side effect once and each receives its own result

### Requirement: Secrets never appear in logs, errors or events

Log records, error response bodies and event payloads produced through the library MUST NOT contain secret values (credentials, tokens, keys). A handler that handles a request bearing credentials SHALL ensure their values do not appear in any of these outputs.

#### Scenario: Credential value is absent from logs and errors

- **GIVEN** a request carries an authentication credential whose value is `secret-token-value`
- **WHEN** the handler logs, answers with an error, or publishes an event
- **THEN** no log record, response body or event payload contains the string `secret-token-value`

### Requirement: Library is consumed as a workspace with zero tooling configuration

The shared library and the sample handler MUST be included by the repository's root tooling command (lint, type check, unit tests) without any change to the tooling configuration, and the root command SHALL exit non-zero if any of them fails.

#### Scenario: Root tooling covers the library automatically

- **GIVEN** the library and sample handler exist as workspaces under the standard repository layout
- **WHEN** the root tooling command is run on a clean checkout
- **THEN** the library's and sample handler's lint, type check and unit tests all run and pass, with no configuration change

#### Scenario: A failing library test fails the root command

- **GIVEN** one unit test in the library is made to fail
- **WHEN** the root tooling command is run
- **THEN** it exits non-zero and its output identifies the failing test

### Requirement: Sample handler demonstrates the conventions end to end

The change SHALL deliver a sample handler built on the library that demonstrates structured logging with a correlation id, TMF-shaped errors, transactional outbox events, and idempotent duplicate handling, covered by automated contract and unit tests that prove a duplicate submission returns the original result.

#### Scenario: Sample handler demonstrates correlation and TMF error shape

- **WHEN** the sample handler's tests run a request with a correlation id and a request that triggers a mapped error
- **THEN** the tests observe the correlation id in the log records and response header, and a TMF-shaped error body with non-empty `code` and `reason`

#### Scenario: Sample handler proves idempotent duplicate handling

- **WHEN** the sample handler's tests submit the same command twice with the same idempotency key
- **THEN** the tests observe one side effect and two identical original results, and the outbox holds exactly one event for the committed state change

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
