# integration-hub Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of the integration hub: how Galaxy talks to external systems — fulfillment platforms (Cosmos, OSO), billing (NRM), inventories and CPQ — and how a new system is onboarded live during a demo without a code deploy. The hub holds a registry of systems (endpoint, auth, secret reference, timeouts, retry policy, rate limit, health check), generic connector transports (REST sync, REST with webhook callback, async queue, polling), mappings between TMF models and system payloads, and callback receivers that correlate inbound completions with waiting work. Simulators stand in for every external system with configurable behavior. All outbound calls pass an SSRF guard.

## Requirements

### Requirement: System registry with TMF630-style management

The hub SHALL maintain a registry of external systems, each entry manageable as a TMF630-style resource with `id`, `href` and `@type`. Collections MUST support `offset`/`limit` with `X-Total-Count` and `X-Result-Count` headers, filtering by `kind` and `mode`, and updates MUST accept `application/merge-patch+json`. Management requires an authorized integration-engineer identity. Secret values MUST NOT be readable through any registry API, log or event.

#### Scenario: Register a system

- **WHEN** an integration engineer registers a system with endpoint, OAuth2 client-credentials auth and a secret reference
- **THEN** the response has status 201 with a registry resource carrying non-empty `id`, `href` and `@type`, and the secret value is not present in the response, any log record or any event

#### Scenario: Read a registry entry without the secret

- **GIVEN** a registered system whose credentials are stored as a secret reference
- **WHEN** the entry is read
- **THEN** the response shows the secret reference identifier but no secret value

#### Scenario: Unauthenticated management is rejected

- **WHEN** a request to create or update a registry entry carries no valid user token
- **THEN** the response has status 401 with a TMF-shaped error body whose `code` and `reason` are non-empty, and no entry is created or changed

#### Scenario: A caller without the integration-engineer role is forbidden

- **GIVEN** an authenticated user who does not hold the integration-engineer role
- **WHEN** the user attempts to create, update or delete a registry entry
- **THEN** the response has status 403 with a TMF-shaped error body, and the entry is unchanged

#### Scenario: Reading an unknown registry entry returns a TMF 404

- **WHEN** a client reads registry entry id `sys-does-not-exist`
- **THEN** the response has status 404 with a TMF-shaped error body whose `code` and `reason` are non-empty

#### Scenario: Invalid registration payload is rejected

- **WHEN** an integration engineer submits a registration request with no base endpoint
- **THEN** the response has status 400 with a TMF-shaped error body whose `code` and `reason` are non-empty, and no entry is created

#### Scenario: Collection retrieval is paginated with totals

- **GIVEN** more registered systems exist than the requested page size
- **WHEN** a client requests the collection with `offset=0` and `limit=10`
- **THEN** the response returns at most 10 items and headers `X-Total-Count` and `X-Result-Count` whose values are consistent with the query

### Requirement: Generic connector transports

The hub SHALL invoke registered systems through generic transports — REST sync, REST with webhook callback, polling, and queue — selectable per entry and per operation without code change, behind one invoke interface taking system id, operation, payload, idempotency key and correlation id, and returning status `completed`, `accepted` or `failed` with an external ref, data or an error.

#### Scenario: Sync call through the REST transport

- **GIVEN** a registered system with an operation whose completion mode is `sync`
- **WHEN** a component invokes it with a valid request
- **THEN** the hub sends the call with the entry's timeout and returns the system's response mapped through the response mapping with status `completed`

#### Scenario: Callback operation returns accepted with an external ref

- **GIVEN** a registered operation whose completion mode is `callback`
- **WHEN** the system accepts the request and returns an external reference
- **THEN** the invoke result has status `accepted` and carries that external reference for correlation

#### Scenario: Polling operation completes from polled status

- **GIVEN** a registered operation whose completion mode is `poll` and a stub system that reports `pending` then `completed`
- **WHEN** the hub polls the status operation until the external work finishes
- **THEN** the invoke result has status `completed` with the final mapped data, and no callback was required

#### Scenario: Queue transport delivers the message

- **GIVEN** a registered system whose operation uses the queue transport
- **WHEN** the hub invokes it
- **THEN** the message is delivered to the configured queue or event channel with the payload and correlation id, and the invoke result has status `accepted`

#### Scenario: Errors are classified retryable or non-retryable

- **GIVEN** a registered system
- **WHEN** the target responds with a timeout, 429 or 5xx
- **THEN** the invoke result has status `failed` with the error classified retryable; and when the target responds with a 4xx validation or auth error, the error is classified non-retryable

#### Scenario: The hub does not retry beyond one immediate connection retry

- **GIVEN** a target that fails the first connection attempt and then succeeds
- **WHEN** a component invokes the operation once
- **THEN** the hub performs at most one immediate connection retry and returns the outcome to the caller; further retrying is the caller's responsibility

#### Scenario: Rate limit is enforced

- **GIVEN** a registered system whose rate limit is configured
- **WHEN** calls exceed the limit
- **THEN** further calls are held or rejected per the configured policy, the system's endpoint is never called beyond the limit, and any throttled call surfaces as a retryable error

#### Scenario: Idempotency key is forwarded and duplicates return the original result

- **GIVEN** a stub target that deduplicates on the idempotency key
- **WHEN** the same invocation (same idempotency key) is submitted twice
- **THEN** the target receives one operation and the second submission returns the original result

#### Scenario: Correlation id is propagated to the target

- **WHEN** a component invokes an operation with correlation id `corr-9`
- **THEN** the outbound request carries `corr-9` so the target and any callback can be correlated

### Requirement: Mappings translate between TMF models and system payloads

The hub SHALL store mappings — versioned JSONata templates translating between TMF/Galaxy resource shapes and a system's payload shapes — creatable, readable and updatable through the hub API without redeployment. Evaluation MUST run against data only, with a time limit, and never access network or files. Agent-proposed mappings MUST be stored as `proposed` and used only after a human activates them.

#### Scenario: Edit a mapping without deploy

- **GIVEN** a mapping between the TMF service-order shape and a fulfillment system's payload
- **WHEN** an integration engineer updates the mapping through the API
- **THEN** subsequent calls use the updated mapping with no redeployment

#### Scenario: Agent-proposed mapping requires activation

- **GIVEN** an agent has proposed a mapping from an uploaded OpenAPI description
- **WHEN** the proposal is inspected before activation
- **THEN** the mapping is stored as `proposed`, not active, and calls do not use it until a human activates it

#### Scenario: A new mapping version does not mutate the old one

- **GIVEN** mapping `map-1` version 1 is active
- **WHEN** a new version of `map-1` is created and activated
- **THEN** both versions are readable with their own content, and calls use only the active version

#### Scenario: An invalid mapping expression is rejected

- **WHEN** an integration engineer saves a mapping whose expression cannot be evaluated
- **THEN** the response has status 400 with a TMF-shaped error body, and the previously active version remains active

#### Scenario: Mapping evaluation exceeding the time limit fails the call

- **GIVEN** an active mapping whose evaluation exceeds the configured time limit
- **WHEN** a call uses that mapping
- **THEN** the call fails with a TMF-shaped error, no partially transformed payload is sent to the target, and the failure is classified retryable

### Requirement: Live onboarding without a code deploy

The hub SHALL support the full onboarding path as configuration only: register a system, upload its OpenAPI description, obtain or activate a mapping, run a test call, and bind the system to a fulfillment pattern step. Switching a registry entry between simulator and live endpoints MUST take effect with no deploy. An uploaded description MUST be stored and usable for mapping proposals and contract checks.

#### Scenario: Switch simulator to live URL with no deploy

- **GIVEN** a registry entry pointing at a simulator endpoint
- **WHEN** the entry's endpoint is updated to a live system URL and the change is saved
- **THEN** subsequent calls go to the live URL, with no deployment performed

#### Scenario: Test call validates onboarding

- **GIVEN** a newly registered system with a mapping
- **WHEN** an integration engineer runs a test call from the hub
- **THEN** the hub reports the system's response or a TMF-shaped error, and the result is visible to the engineer

#### Scenario: Test call is idempotent under resubmission

- **GIVEN** a test call submitted with an `Idempotency-Key`
- **WHEN** the same test call is resubmitted with the same key
- **THEN** the original result is returned and the target system is not called a second time

#### Scenario: Upload an OpenAPI description

- **WHEN** an integration engineer uploads a valid OpenAPI description for a registered system
- **THEN** the description is stored, retrievable for that system, and usable as input for mapping proposals; an upload that is not a valid OpenAPI description is rejected with status 400 and a TMF-shaped error

### Requirement: SSRF guard on all outbound calls

Every outbound call made through the hub MUST pass an SSRF guard: https only, target host registered and validated, and calls to private, loopback, link-local or cloud-metadata address ranges rejected before any network request with a TMF-shaped error. The guard MUST re-check the resolved address on every DNS resolution; in `live` mode only registered hosts are allowed.

#### Scenario: Call to a metadata address is rejected

- **WHEN** a call is attempted to a registered entry whose endpoint resolves to a link-local or metadata address range
- **THEN** the call is rejected with a TMF-shaped 400 error before any network request is made

#### Scenario: Call to an unregistered host is rejected

- **WHEN** a call is attempted to a host that is not registered
- **THEN** the call is rejected with a TMF-shaped error and no network request is made

#### Scenario: Plain http endpoint is rejected

- **WHEN** a registration or call targets an `http://` (non-https) endpoint
- **THEN** the request is rejected with a TMF-shaped error and no network request is made

#### Scenario: Re-resolution to a private address is rejected

- **GIVEN** a registered entry whose hostname resolves to a public address at validation time
- **WHEN** a subsequent call resolves the same hostname to a private or loopback address
- **THEN** the call is rejected with a TMF-shaped error before any network request reaches the private address

### Requirement: Callbacks are authenticated and correlated

Callback receivers SHALL accept inbound completions at a per-system endpoint, MUST verify an HMAC signature (timestamped, with a 5-minute replay window) or an OAuth bearer token, and MUST correlate the callback with the waiting work by system id and external reference. Unauthenticated or uncorrelatable callbacks MUST be rejected; a valid callback resolves exactly one wait and duplicates MUST NOT resolve it twice.

#### Scenario: Valid callback resolves the waiting work once

- **GIVEN** work waiting for a callback with correlation id `corr-1`
- **WHEN** the system delivers a correctly signed callback for `corr-1`, and then delivers it again
- **THEN** the first delivery resolves the wait and the duplicate is acknowledged without side effects

#### Scenario: Unsigned callback is rejected

- **WHEN** a callback arrives without a valid signature or token
- **THEN** the response rejects it with an error status, the callback is not processed, and the rejection is logged with its correlation id

#### Scenario: Stale signature outside the replay window is rejected

- **GIVEN** a callback whose signature timestamp is older than 5 minutes
- **WHEN** the callback is delivered
- **THEN** the response rejects it with an error status and the waiting work is not resolved

#### Scenario: Unknown external reference is stored for audit

- **WHEN** a correctly signed callback arrives for an external reference with no matching wait
- **THEN** the response has status 202, the callback is stored for audit, and no wait is resolved

#### Scenario: Callback payload failing the response mapping is rejected

- **GIVEN** a registered operation with a response mapping
- **WHEN** a correctly signed callback arrives whose payload does not satisfy the response mapping
- **THEN** the response rejects it with a 4xx TMF-shaped error, the wait is not resolved, and the rejection is recorded for audit

#### Scenario: Callback for an unregistered system is rejected

- **WHEN** a callback arrives for a system id that is not registered
- **THEN** the response has status 404 with a TMF-shaped error body and the callback is not processed

### Requirement: Simulators mimic vendor systems with configurable behavior

For every external system Galaxy integrates, a simulator SHALL be available exposing a vendor-like API with its own published description, and its behavior MUST be configurable: latency, failure rate, callback delay and scripted scenarios (for example "fail the first attempt, succeed on retry"). A simulator MUST be switchable in the registry to a live endpoint without deploy.

#### Scenario: Scripted failure scenario drives retry

- **GIVEN** a simulator configured with a scenario that fails the first call and succeeds thereafter
- **WHEN** a plan item calls it with retries enabled
- **THEN** the first call fails, the retry succeeds, and the item completes

#### Scenario: Configurable callback delay

- **GIVEN** a simulator configured with a callback delay longer than the waiting work's callback deadline
- **WHEN** work waits for its callback
- **THEN** the work falls back to polling and still completes from the polled status

### Requirement: Registry entries declare endpoint, authentication, operations and policies

Each registry entry SHALL declare a unique id, kind (fulfillment, billing, inventory, party, cpq, agreement), mode (`simulator` or `live`), base endpoint URL, authentication type (none, API key, basic, OAuth2 client credentials) with a secret reference, callback verification config, timeouts, retry policy, rate limit, health check and named operations. Each operation declares method, path, completion mode (`callback`, `sync` or `poll`), mapping refs and an external-ref path.

#### Scenario: A complete entry is created and readable

- **WHEN** an integration engineer creates an entry with kind `fulfillment`, mode `simulator`, an https endpoint, OAuth2 auth with a secret reference, and one operation with completion mode `callback`
- **THEN** the response has status 201 and a subsequent read returns every declared field, including the secret reference identifier and the operation's completion mode and mapping references, with no secret value anywhere

#### Scenario: An entry with an invalid enum is rejected

- **WHEN** a registration request declares kind `telepathy` or an operation with completion mode `teleport`
- **THEN** the response has status 400 with a TMF-shaped error body naming the offending field, and no entry is created

#### Scenario: An entry carrying a raw secret value is rejected

- **WHEN** a registration request supplies an authentication secret value inline instead of a secret reference
- **THEN** the response has status 400 with a TMF-shaped error body, and no secret value is stored, logged or echoed

#### Scenario: An agreement-kind entry is created and filterable

- **GIVEN** a registry containing an agreement system entry with kind `agreement` alongside entries of other kinds
- **WHEN** an integration engineer creates the entry with kind `agreement` and then filters the collection by `kind=agreement`
- **THEN** the entry is created with status 201 and the filtered collection returns only agreement-kind entries

### Requirement: Registry changes are versioned and audited

Every create, update, endpoint change and mode switch SHALL produce a new immutable version of the entry and an audit record capturing the actor, timestamp and changed fields. Prior versions MUST remain readable, and the current version MUST determine call behavior.

#### Scenario: An update creates a new version without mutating the old one

- **GIVEN** registry entry `sys-1` at version 1 pointing at a simulator endpoint
- **WHEN** the entry's base endpoint is updated to a live URL
- **THEN** version 2 is readable as a distinct version with the new endpoint, version 1 remains readable with the original endpoint unchanged, and subsequent calls use version 2

#### Scenario: An audit record is retrievable

- **GIVEN** an integration engineer updated a registry entry
- **WHEN** the audit trail for that entry is read
- **THEN** it contains a record with the acting identity, the timestamp and the changed fields of that update

### Requirement: Health checks monitor registered systems

The hub SHALL run scheduled health checks for every registered entry at its configured interval and expose the resulting status through the registry API. An unhealthy system MUST raise a warning visible to operators but MUST NOT block calls, which are still attempted.

#### Scenario: Healthy status is visible

- **GIVEN** a registered system whose health endpoint responds successfully
- **WHEN** a scheduled health check runs and the entry is read
- **THEN** the entry reports health status `healthy` with the last check timestamp

#### Scenario: Unhealthy system warns but calls are still attempted

- **GIVEN** a registered system whose health check fails
- **WHEN** the entry is read and a component invokes one of its operations
- **THEN** the entry reports an unhealthy status with a warning, and the invocation is still attempted against the system

#### Scenario: Health check interval change takes effect without deploy

- **GIVEN** a registered entry whose health check runs every 5 minutes
- **WHEN** an integration engineer updates the interval through the API
- **THEN** subsequent health checks run at the new interval with no deployment

### Requirement: Invoke path-parameter substitution makes read-by-id operations expressible

The hub SHALL let a registered operation declare path parameters mapping each `{name}` placeholder in the operation's path to a payload field name. At invoke time the hub MUST resolve each placeholder from the payload, URL-encode the value and substitute it into the path before the SSRF guard validates the resulting URL; the target host is always the registry entry's base endpoint. The invoke wire shape, authentication and idempotency are unchanged.

#### Scenario: A read-by-id operation is invoked with the payload value substituted into the path

- **GIVEN** a registered system whose base endpoint is an https URL and whose operation declares method `GET`, path `/tmf-api/agreementManagement/v5/agreement/{id}`, completion mode `sync`, and path parameters mapping `id` to the payload field `agreementId`
- **WHEN** a component invokes that operation with payload `{ "agreementId": "agr-1" }`
- **THEN** the hub sends `GET <base endpoint>/tmf-api/agreementManagement/v5/agreement/agr-1` and returns the system's response with status `completed`

#### Scenario: A substituted value is URL-encoded

- **GIVEN** a registered operation whose path contains `{id}` mapped to payload field `agreementId`
- **WHEN** the operation is invoked with payload `{ "agreementId": "agr 1" }`
- **THEN** the request path carries the encoded value `agr%201` in the substituted segment

#### Scenario: Operations without path parameters are unchanged

- **GIVEN** a registered operation with no path parameters and a path containing no placeholders
- **WHEN** a component invokes it
- **THEN** the target URL is the entry's base endpoint followed by the operation path verbatim, exactly as before this behavior existed

#### Scenario: An invalid path-parameter declaration is rejected at save time

- **WHEN** a registry save declares an operation whose path contains a `{name}` placeholder with no matching path-parameters entry, or whose path-parameters value is not a non-empty payload field name
- **THEN** the response has status 400 with a TMF-shaped error body naming the offending operation, and no entry is created or changed

#### Scenario: A missing or empty payload value fails the invoke without calling the target

- **GIVEN** a registered operation whose path contains `{id}` mapped to payload field `agreementId`
- **WHEN** the operation is invoked with a payload that omits `agreementId` or carries it as an empty value
- **THEN** the invoke result has status `failed` with a non-retryable error naming the missing field, and no request is sent to the target system

#### Scenario: Substitution cannot redirect the call to another host

- **GIVEN** a registered operation whose path contains `{id}` mapped to payload field `agreementId`
- **WHEN** the operation is invoked with a payload value that looks like a URL or host, such as `//evil.example.com/x`
- **THEN** the value is substituted as an encoded path segment only, the call is still made to the registry entry's registered base endpoint, and the SSRF guard validates the fully-substituted URL

### Requirement: Invoke query-parameter substitution makes filtered collection reads expressible

The hub SHALL let a registered operation declare query parameters, each mapping a query-parameter name to a payload field name. At invoke time the hub MUST append each declared parameter, URL-encoded, only when its payload field is present and non-empty; absent or empty fields MUST be omitted, so one operation serves filtered and unfiltered reads. The SSRF guard MUST validate the fully-built URL before any request is sent.

#### Scenario: A filtered collection read is invoked with payload fields appended as query parameters

- **GIVEN** a registered inventory system whose operation declares method `GET`, path `/tmf-api/inventoryManagement/v5/serviceInventory`, and query parameters mapping `customerId` to payload field `customerId`, `siteId` to payload field `siteId`, `state` to payload field `state`, `offset` to payload field `offset` and `limit` to payload field `limit`
- **WHEN** a component invokes it with payload `{ "customerId": "cust-1", "siteId": "site-1", "state": "active", "offset": 0, "limit": 10 }`
- **THEN** the hub sends `GET <base endpoint>/tmf-api/inventoryManagement/v5/serviceInventory?customerId=cust-1&siteId=site-1&state=active&offset=0&limit=10` and returns the system's response with status `completed`

#### Scenario: An absent filter field omits its query parameter

- **GIVEN** the same operation as above
- **WHEN** a component invokes it with payload `{ "customerId": "cust-1", "offset": 0, "limit": 10 }` and no `siteId` or `state`
- **THEN** the hub sends the request without `siteId` or `state` query parameters and the call proceeds

#### Scenario: Query parameter values are URL-encoded

- **GIVEN** the same operation as above
- **WHEN** a component invokes it with payload `{ "customerId": "cust 1&x=2" }`
- **THEN** the request query carries the encoded value `customerId=cust%201%26x%3D2` and no additional parameter is injected

#### Scenario: The SSRF guard validates the fully-built URL

- **GIVEN** a registered system whose base endpoint is an https URL on a registered host
- **WHEN** a filtered collection read is invoked with query parameters
- **THEN** the SSRF guard validates the fully-built URL against the registry entry's base endpoint and a call to a non-registered host is impossible regardless of the query parameters

### Requirement: Query-parameter declarations are save-time validated and backward compatible

A registry save declaring a query parameter whose payload-field mapping is not a non-empty payload field name MUST be rejected with a TMF-shaped 400 and no entry created or changed. Operations without declared query parameters MUST behave exactly as before this capability existed.

#### Scenario: An invalid query-parameter declaration is rejected at save time

- **WHEN** a registry save declares a query parameter whose payload-field mapping is missing or empty
- **THEN** the response has status 400 with a TMF-shaped error body naming the invalid declaration, and no entry is created or changed

#### Scenario: Operations without query parameters are unchanged

- **GIVEN** a registered system whose operation declares no query parameters
- **WHEN** the operation is invoked
- **THEN** the target URL is the registry entry's base endpoint followed by the operation path verbatim (with any path-parameter substitution per the existing behavior), exactly as before this capability existed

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

### Requirement: Capability vocabulary is a TMF630-style registry

The hub SHALL expose an abstract capability vocabulary as `capability` resources supporting create, read by id and collection retrieval, each with `id`, `href`, `@type`, a unique lowerCamelCase `name` and an optional description. Collections MUST support `offset`/`limit` with `X-Total-Count`/`X-Result-Count` and `fields=`. An unknown id returns a TMF-shaped 404; an invalid or duplicate name returns a 400 or 409 naming the value, and nothing is stored or changed.

#### Scenario: Register a capability

- **WHEN** an integration engineer registers a capability with name `activateService` and description `Activate a service at a site`
- **THEN** the response has status 201 with a `Location` header and a body carrying non-empty `id`, `href` and `@type`, name `activateService` and the description, and reading it by id returns the same entry

#### Scenario: Reading an unknown capability returns a TMF 404

- **WHEN** a client reads capability id `cap-does-not-exist`
- **THEN** the response has status 404 with a TMF-shaped error body whose `code` and `reason` are non-empty

#### Scenario: An invalid capability name is rejected

- **WHEN** an integration engineer creates a capability named `Activate Service`
- **THEN** the response has status 400 with a TMF-shaped error body naming `Activate Service`, and no entry is created

#### Scenario: A duplicate capability name is a conflict

- **GIVEN** capability `activateService` is registered
- **WHEN** an integration engineer creates another capability named `activateService`
- **THEN** the response has status 409 with a TMF-shaped error body naming `activateService`, and only one entry exists

#### Scenario: Capability collection retrieval is paginated with totals

- **GIVEN** more registered capabilities exist than the requested page size
- **WHEN** a client requests the collection with `offset=0` and `limit=10`
- **THEN** the response returns at most 10 items with `X-Total-Count` and `X-Result-Count` headers consistent with the query

### Requirement: Capability and routing configuration requires integration-engineer authorization

Every capability, adapter and routing operation SHALL require a valid access token. Mutating capability definitions, capability adapters and routing rules MUST require the integration-engineer role: a missing or invalid token yields 401 and a caller without the role yields 403, each TMF-shaped and changing nothing. Reads and resolution MUST require hub read authorization; a caller lacking it yields 403.

#### Scenario: Unauthenticated capability management is rejected

- **WHEN** a request to create a capability carries no valid access token
- **THEN** the response has status 401 with a TMF-shaped error body whose `code` and `reason` are non-empty, and no capability is created

#### Scenario: A caller without the integration-engineer role is forbidden

- **GIVEN** an authenticated user who holds only the customer-project-manager role
- **WHEN** the user attempts to create a capability adapter and separately a routing rule
- **THEN** each response has status 403 with a TMF-shaped error body, and nothing is created or changed

#### Scenario: A caller without hub read authorization cannot read capability configuration

- **GIVEN** an authenticated user who holds only the customer-project-manager role
- **WHEN** the user reads the capability collection, a routing rule and a resolution query result
- **THEN** each response has status 403 with a TMF-shaped error body and no configuration data is returned

#### Scenario: An authorized integration engineer can read and write capability configuration

- **GIVEN** an authenticated caller holding the integration-engineer role and hub read authorization
- **WHEN** the caller creates a capability and then reads the capability collection
- **THEN** the creation returns status 201 and the collection read returns status 200 including the created capability

### Requirement: Capability adapters bind a capability to a registered system operation

A capability adapter SHALL be a TMF630-style resource binding one registered capability to one named operation of one registered system, declaring `capability`, `systemId` and `operation`, with create, read by id and collection retrieval. A save naming an unregistered capability, an unregistered system or an operation the system does not declare MUST be rejected with 400 naming the offending field and storing nothing; an unknown adapter id returns a TMF-shaped 404.

#### Scenario: Create a capability adapter

- **GIVEN** capability `provisionDevice` is registered and system `acme-fulfillment` is registered with operation `provisionDevice`
- **WHEN** an integration engineer creates an adapter with capability `provisionDevice`, systemId `acme-fulfillment` and operation `provisionDevice`
- **THEN** the response has status 201 with non-empty `id`, `href` and `@type`, and reading the adapter by id returns the declared capability, systemId and operation

#### Scenario: An adapter naming an unregistered capability is rejected

- **WHEN** an integration engineer creates an adapter with capability `teleportCustomer`, systemId `acme-fulfillment` and operation `provisionDevice`
- **THEN** the response has status 400 with a TMF-shaped error body naming `teleportCustomer`, and no adapter is created

#### Scenario: An adapter naming an unregistered system is rejected

- **GIVEN** capability `provisionDevice` is registered and no system `ghost-system` is registered
- **WHEN** an integration engineer creates an adapter with capability `provisionDevice`, systemId `ghost-system` and operation `provisionDevice`
- **THEN** the response has status 400 with a TMF-shaped error body naming `ghost-system`, and no adapter is created

#### Scenario: An adapter naming an undeclared operation is rejected

- **GIVEN** capability `provisionDevice` is registered and system `acme-fulfillment` declares only operation `activateService`
- **WHEN** an integration engineer creates an adapter with capability `provisionDevice`, systemId `acme-fulfillment` and operation `provisionDevice`
- **THEN** the response has status 400 with a TMF-shaped error body naming `provisionDevice` and `acme-fulfillment`, and no adapter is created

#### Scenario: Reading an unknown adapter returns a TMF 404

- **WHEN** a client reads capability adapter id `ca-does-not-exist`
- **THEN** the response has status 404 with a TMF-shaped error body whose `code` and `reason` are non-empty

### Requirement: Routing rules are effective-dated, context-keyed configuration

The hub SHALL store capability routing rules as TMF630-style `capabilityRoute` resources with `capability`, `conditions`, `priority`, `adapterId`, required `effectiveFrom` and optional `effectiveTo`, supporting create, read by id, collection retrieval filtered by `capability`, and merge-patch. Conditions map context attributes `vendor`, `productSpecificationId`, `region` and `customerId` to non-empty string values; `{}` is a default rule. Priority is a positive integer unique per capability.

#### Scenario: Create a routing rule with conditions and an effective window

- **GIVEN** capability `provisionDevice` and adapter `ca-acme-provision` for that capability are registered
- **WHEN** an integration engineer creates a routing rule with capability `provisionDevice`, conditions `{"vendor": "ACME", "region": "US"}`, priority 10, adapterId `ca-acme-provision` and effectiveFrom `2026-12-01T00:00:00Z`
- **THEN** the response has status 201 with non-empty `id`, `href` and `@type`, and reading the rule by id returns the capability, both conditions, priority 10, the adapter id and the effective window

#### Scenario: Routing rule collection is filterable by capability and paginated

- **GIVEN** routing rules exist for capabilities `provisionDevice` and `activateService`
- **WHEN** a client requests the collection filtered by capability `provisionDevice` with `offset=0` and `limit=10`
- **THEN** every returned rule belongs to `provisionDevice`, and `X-Total-Count` and `X-Result-Count` are consistent with the query

#### Scenario: A default rule with no conditions is accepted

- **WHEN** an integration engineer creates a routing rule for capability `scheduleInstall` with an empty `conditions` object, priority 100, adapterId `ca-shared-schedule` and effectiveFrom `2026-12-01T00:00:00Z`
- **THEN** the response has status 201 and reading the rule returns an empty conditions object with the other declared fields

### Requirement: Routing rule validation rejects invalid configuration

A routing rule save MUST be rejected with a TMF-shaped 400 naming the offending value, storing nothing, for an unknown condition attribute, empty or non-string condition value, unregistered capability, unknown adapter, adapter of another capability, non-positive or non-integer priority, malformed `effectiveFrom` or `effectiveTo`, or `effectiveTo` not after `effectiveFrom`. A priority used by another rule of the same capability is a TMF-shaped 409.

#### Scenario: An unknown condition attribute is rejected

- **GIVEN** capability `provisionDevice` and adapter `ca-acme-provision` are registered
- **WHEN** an integration engineer creates a routing rule for `provisionDevice` with conditions `{"country": "US"}`
- **THEN** the response has status 400 with a TMF-shaped error body naming `country`, and no rule is stored

#### Scenario: An empty condition value is rejected

- **WHEN** an integration engineer creates a routing rule with conditions `{"vendor": ""}`
- **THEN** the response has status 400 with a TMF-shaped error body naming `vendor`, and no rule is stored

#### Scenario: An invalid effective window is rejected

- **WHEN** an integration engineer creates a routing rule with effectiveFrom `2026-12-01T00:00:00Z` and effectiveTo `2026-11-01T00:00:00Z`
- **THEN** the response has status 400 with a TMF-shaped error body naming `effectiveTo`, and no rule is stored

#### Scenario: An adapter of another capability is rejected

- **GIVEN** adapter `ca-acme-activate` is registered for capability `activateService`
- **WHEN** an integration engineer creates a routing rule for capability `provisionDevice` targeting `ca-acme-activate`
- **THEN** the response has status 400 with a TMF-shaped error body naming `provisionDevice` and `ca-acme-activate`, and no rule is stored

#### Scenario: A duplicate priority within a capability is a conflict

- **GIVEN** capability `provisionDevice` has a routing rule with priority 10
- **WHEN** an integration engineer creates another routing rule for `provisionDevice` with priority 10
- **THEN** the response has status 409 with a TMF-shaped error body naming the conflicting rule, and no second rule is stored

#### Scenario: An unregistered capability is rejected

- **WHEN** an integration engineer creates a routing rule for capability `teleportCustomer`
- **THEN** the response has status 400 with a TMF-shaped error body naming `teleportCustomer`, and no rule is stored

### Requirement: Routing rules are versioned, audited and capability-immutable

Every create or update of a routing rule SHALL produce a new immutable version and an audit record carrying the acting identity, timestamp and changed fields. Prior versions MUST remain readable and the current version MUST determine resolution. A merge-patch MUST reject changing `capability` with a TMF-shaped 400 naming the field, leaving the current version in force.

#### Scenario: Updating a routing rule creates a new version and an audit record

- **GIVEN** routing rule `route-1` version 1 has capability `provisionDevice`, conditions `{"vendor": "ACME"}`, priority 10 and effectiveFrom `2026-12-01T00:00:00Z`
- **WHEN** an integration engineer sends a merge-patch adding condition `region` `US` and setting effectiveTo `2027-01-01T00:00:00Z`
- **THEN** version 2 is readable with both conditions and the effective window, version 1 remains readable with its original content, and the audit trail contains a record with the acting identity, a timestamp and the changed fields, and subsequent resolution uses version 2

#### Scenario: Patching a routing rule's capability is refused

- **GIVEN** routing rule `route-1` for capability `provisionDevice`
- **WHEN** a client sends a merge-patch attempting to change `capability` to `activateService`
- **THEN** the response has status 400 with a TMF-shaped error body naming `capability`, and the rule remains unchanged

### Requirement: Capability routing resolution is deterministic and context-based

For a capability, context and resolution instant, the hub SHALL consider routing rules for that capability effective at the instant (`effectiveFrom` ≤ instant < `effectiveTo`) whose every declared condition equals the corresponding context value exactly; the matching rule with the smallest priority MUST win, a zero-condition rule matches every context, and no matching rule resolves to the generic manual adapter. The same capability, context and instant MUST always yield the same result.

#### Scenario: The matching rule with the smallest priority wins

- **GIVEN** capability `activateService` has an effective rule with priority 20 and condition `{"region": "US"}` targeting `ca-shared-activate`, and an effective rule with priority 5 and conditions `{"region": "US", "vendor": "ACME"}` targeting `ca-acme-activate`
- **WHEN** resolution runs for capability `activateService`, context `{"region": "US", "vendor": "ACME"}`, at an instant inside both rules' effective windows
- **THEN** the selected rule is the priority 5 rule and the resolution reports adapter `ca-acme-activate`

#### Scenario: A rule with a mismatching condition does not match

- **GIVEN** the only effective rule for capability `activateService` has condition `{"vendor": "ACME"}` targeting `ca-acme-activate`
- **WHEN** resolution runs for context `{"vendor": "BETA"}` at an instant inside the rule's effective window
- **THEN** the rule does not match and the resolution reports adapter kind `manual`

#### Scenario: A default rule matches any context

- **GIVEN** capability `scheduleInstall` has an effective default rule with no conditions, priority 100, targeting `ca-shared-schedule`, and an effective rule with condition `{"vendor": "ACME"}`, priority 10, targeting `ca-acme-schedule`
- **WHEN** resolution runs for context `{"vendor": "BETA"}`
- **THEN** the priority 100 default rule is selected and the resolution reports adapter `ca-shared-schedule`

#### Scenario: A rule applies only within its effective window

- **GIVEN** capability `provisionDevice` has one rule effective from `2027-01-01T00:00:00Z` to `2028-01-01T00:00:00Z` targeting `ca-acme-provision`
- **WHEN** resolution runs at `2026-12-31T23:59:59Z`
- **THEN** the resolution is `manual`
- **AND WHEN** resolution runs at `2027-06-01T00:00:00Z`
- **THEN** the resolution reports adapter `ca-acme-provision`
- **AND WHEN** resolution runs at `2028-01-01T00:00:00Z`
- **THEN** the resolution is `manual`

#### Scenario: The same input resolves identically on repetition

- **GIVEN** an effective rule matching capability `activateService`, context `{"vendor": "ACME", "region": "US"}` and instant `2026-12-15T10:00:00Z`
- **WHEN** resolution runs twice with those exact inputs
- **THEN** both results report the same adapter, routing rule and system operation

### Requirement: Capability routing resolution is queryable without side effects

The hub SHALL answer a resolution query given a capability, context and optional instant (default current time), returning the capability, instant, adapter kind (`automated` or `manual`), adapter id, routing-rule id, system id and operation for an automated adapter, and none of those for the manual fallback. The query MUST NOT change state, call a target or publish an event. An unregistered capability is 404; a malformed instant or context attribute is 400, TMF-shaped.

#### Scenario: Resolution query returns the selected automated adapter

- **GIVEN** an effective rule targeting adapter `ca-acme-activate` on system `acme-fulfillment`, operation `activateService`, with routing rule id `route-7`
- **WHEN** a caller with hub read authorization performs a resolution query for capability `activateService`, context `{"vendor": "ACME", "region": "US"}` and instant `2026-12-15T10:00:00Z`
- **THEN** the response has status 200 and reports capability `activateService`, resolvedAt `2026-12-15T10:00:00Z`, adapter kind `automated`, adapterId `ca-acme-activate`, routingRuleId `route-7`, systemId `acme-fulfillment` and operation `activateService`, and no plan, task, event or outbound call is produced

#### Scenario: Resolution query returns the manual fallback when no rule matches

- **GIVEN** capability `provisionDevice` has no routing rule matching context `{"vendor": "GAMMA"}`
- **WHEN** a caller with hub read authorization performs a resolution query for capability `provisionDevice` and context `{"vendor": "GAMMA"}`
- **THEN** the response has status 200 and reports adapter kind `manual`, with no adapter id, routing-rule id, system id or operation

#### Scenario: An invalid resolution query is rejected

- **WHEN** a caller performs a resolution query for capability `teleportCustomer` that is not registered, and separately for capability `activateService` with the instant value `tomorrow`
- **THEN** the first response has status 404 and the second status 400, each with a TMF-shaped error body whose `code` and `reason` are non-empty

### Requirement: Every capability has a generic manual adapter fallback

Every registered capability SHALL have a generic manual adapter. When no automated routing rule matches a capability call at the resolution instant, resolution MUST select that capability's manual adapter, reporting the capability and the manual adapter kind with no adapter, routing rule, system or operation. A manual resolution for one capability MUST NOT alter how any other capability resolves for the same context.

#### Scenario: A capability with no matching route resolves to its manual adapter

- **GIVEN** capability `provisionDevice` is registered and has no routing rule matching context `{"vendor": "GAMMA"}`
- **WHEN** resolution runs for capability `provisionDevice` and context `{"vendor": "GAMMA"}`
- **THEN** the resolution reports capability `provisionDevice`, adapter kind `manual`, and no adapter id, routing-rule id, system id or operation

#### Scenario: Manual fallback is resolved per capability

- **GIVEN** capability `provisionDevice` has no rule matching context `{"vendor": "GAMMA"}`, capability `activateService` has an effective rule with condition `{"vendor": "GAMMA"}` targeting `ca-gamma-activate`, and capability `scheduleInstall` has an effective default rule targeting `ca-shared-schedule`
- **WHEN** resolution runs for each capability with context `{"vendor": "GAMMA"}`
- **THEN** `provisionDevice` resolves to `manual` while `activateService` resolves to `ca-gamma-activate` and `scheduleInstall` resolves to `ca-shared-schedule`, and the manual outcome for `provisionDevice` does not change the other two results

### Requirement: Routing configuration changes take effect by effective date with no deployment

Effective dates MUST be honoured at the resolution instant, so a scheduled routing rule takes effect without a deployment, and adding a new vendor for an existing capability MUST be satisfiable by a capability adapter plus a routing rule alone. A routing change MUST NOT require a change to any capability definition or call pattern.

#### Scenario: A scheduled rule takes effect at its effective instant

- **WHEN** an integration engineer creates a routing rule for capability `provisionDevice`, condition `{"vendor": "BETA"}`, priority 10, adapterId `ca-beta-provision` and effectiveFrom `2027-01-01T00:00:00Z`
- **THEN** a resolution before `2027-01-01T00:00:00Z` reports `manual`, and a resolution from `2027-01-01T00:00:00Z` onwards reports adapter `ca-beta-provision` on its registered system and operation, with no deployment performed

#### Scenario: A new vendor adapter is onboarded through adapter and routing configuration only

- **GIVEN** capability `activateService` is registered, system `vendor-b` is registered with operation `activateService` and an active mapping, and capability definition `activateService` is unchanged
- **WHEN** an integration engineer creates adapter `ca-vendor-b-activate` for capability `activateService`, systemId `vendor-b` and operation `activateService`, and creates a routing rule with capability `activateService`, condition `{"vendor": "VENDOR-B"}`, priority 10, adapterId `ca-vendor-b-activate` and effectiveFrom `2026-12-01T00:00:00Z`
- **THEN** resolution for capability `activateService` and context `{"vendor": "VENDOR-B"}` at `2026-12-15T10:00:00Z` reports automated adapter `ca-vendor-b-activate` on system `vendor-b` operation `activateService`, with no change to the capability definition and no deployment

#### Scenario: A scheduled routing rule swaps the adapter from its effective instant

- **GIVEN** capability `activateService` has an effective rule with condition `{"productSpecificationId": "ps-1"}`, priority 20, adapterId `ca-vendor-a-activate` and effectiveFrom `2026-01-01T00:00:00Z`
- **WHEN** an integration engineer creates a rule for capability `activateService` with the same condition `{"productSpecificationId": "ps-1"}`, priority 10, adapterId `ca-vendor-b-activate` and effectiveFrom `2027-01-01T00:00:00Z`
- **THEN** resolution for context `{"productSpecificationId": "ps-1"}` at `2026-12-31T23:59:59Z` reports adapter `ca-vendor-a-activate`
- **AND WHEN** resolution runs at `2027-01-01T00:00:00Z`
- **THEN** it reports adapter `ca-vendor-b-activate`, with no deployment performed

### Requirement: Capability and routing configuration creation is idempotent

Creating a capability definition, a capability adapter or a routing rule MUST accept an `Idempotency-Key` header. Re-submitting the same request with the same key MUST return the original status and resource identity and MUST NOT create a second entry or version; different keys with identical content MUST create separate entries where the resource type allows it.

#### Scenario: Re-submitting an adapter creation with the same key returns the original

- **GIVEN** a capability adapter creation with `Idempotency-Key` `key-1` returned status 201 with adapter id `ca-1`
- **WHEN** the request is re-submitted with `key-1`
- **THEN** the response carries adapter id `ca-1` and exactly one adapter exists

#### Scenario: Different keys create separate adapters

- **WHEN** two identical capability adapter creations are submitted with `Idempotency-Key` `key-2` and `Idempotency-Key` `key-3` respectively
- **THEN** two distinct adapters exist with different ids
