# integration-hub Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of the integration hub: how Galaxy talks to external systems — fulfillment platforms (Cosmos, OSO), billing (NRM), inventories and CPQ — and how a new system is onboarded live during a demo without a code deploy. The hub holds a registry of systems (endpoint, auth, secret reference, timeouts, retry policy, rate limit, health check), generic connector transports (REST sync, REST with webhook callback, async queue, polling), mappings between TMF models and system payloads, and callback receivers that correlate inbound completions with waiting work. Simulators stand in for every external system with configurable behavior. All outbound calls pass an SSRF guard.

## Requirements

### Requirement: System registry with TMF630-style management

The hub SHALL maintain a registry of external systems, each entry declaring its endpoint, authentication type (API key, OAuth2 client credentials, basic), a secret reference (never the secret value), timeouts, retry policy, rate limit and health check. Registry entries MUST be manageable as TMF630-style resources with `id`, `href` and `@type`, collection pagination with `X-Total-Count`, and merge-patch updates. Secret values MUST NOT be readable through any registry API, log or event.

#### Scenario: Register a system

- **WHEN** an integration engineer registers a system with endpoint, OAuth2 client-credentials auth and a secret reference
- **THEN** the response has status 201 with a registry resource carrying non-empty `id`, `href` and `@type`, and the secret value is not present in the response, any log record or any event

#### Scenario: Read a registry entry without the secret

- **GIVEN** a registered system whose credentials are stored as a secret reference
- **WHEN** the entry is read
- **THEN** the response shows the secret reference identifier but no secret value

### Requirement: Generic connector transports

The hub SHALL invoke registered systems through generic transports: REST sync, REST with webhook callback, async queue, and polling. A transport MUST be selectable per registry entry and per call without code change, and outbound calls MUST carry the registry entry's timeout, retry policy and rate limit.

#### Scenario: Sync call through the REST transport

- **GIVEN** a registered system with the REST sync transport
- **WHEN** a component invokes it with a valid request
- **THEN** the hub sends the call with the entry's timeout and retry policy and returns the system's response to the caller

#### Scenario: Rate limit is enforced

- **GIVEN** a registered system whose rate limit is configured
- **WHEN** calls exceed the limit
- **THEN** further calls are held or rejected per the configured policy, and the system's endpoint is never called beyond the limit

### Requirement: Mappings translate between TMF models and system payloads

The hub SHALL store mappings — data-defined translation templates between TMF resource shapes and a system's payload shapes — editable through the hub's API without redeployment. An agent MAY propose a mapping from an uploaded OpenAPI description, but a proposed mapping MUST be reviewed and activated by a human before it is used.

#### Scenario: Edit a mapping without deploy

- **GIVEN** a mapping between the TMF service-order shape and a fulfillment system's payload
- **WHEN** an integration engineer updates the mapping through the API
- **THEN** subsequent calls use the updated mapping with no redeployment

#### Scenario: Agent-proposed mapping requires activation

- **GIVEN** an agent has proposed a mapping from an uploaded OpenAPI description
- **WHEN** the proposal is inspected before activation
- **THEN** the mapping is stored as proposed, not active, and calls do not use it until a human activates it

### Requirement: Live onboarding without a code deploy

The hub SHALL support the full onboarding path as configuration only: register a system → upload its OpenAPI description → obtain a proposed mapping → run a test call → bind the system to a fulfillment pattern step → run an order through it. Switching a registry entry from a simulator endpoint to a live URL MUST take effect with no deploy, and the live endpoint MUST be reachable over the public internet.

#### Scenario: Switch simulator to live URL with no deploy

- **GIVEN** a registry entry pointing at a simulator endpoint
- **WHEN** the entry's endpoint is updated to a live system URL and the change is saved
- **THEN** subsequent calls go to the live URL, with no deployment performed

#### Scenario: Test call validates onboarding

- **GIVEN** a newly registered system with a mapping
- **WHEN** an integration engineer runs a test call from the hub
- **THEN** the hub reports the system's response or a TMF-shaped error, and the result is visible to the engineer

### Requirement: SSRF guard on all outbound calls

Every outbound call made through the hub MUST pass an SSRF guard: the target host MUST be a registered, validated host, and calls to private, link-local or cloud-metadata address ranges MUST be rejected before any network request is made, with a TMF-shaped error.

#### Scenario: Call to a metadata address is rejected

- **WHEN** a call is attempted to a registered entry whose endpoint resolves to a link-local or metadata address range
- **THEN** the call is rejected with a TMF-shaped 400 error before any network request is made

#### Scenario: Call to an unregistered host is rejected

- **WHEN** a call is attempted to a host that is not registered
- **THEN** the call is rejected with a TMF-shaped error and no network request is made

### Requirement: Callbacks are authenticated and correlated

Callback receivers SHALL accept inbound completions from systems, MUST verify the callback's signature or token, and MUST correlate the callback with the waiting work (plan item or poll) by its correlation identifiers. An unauthenticated or uncorrelatable callback MUST be rejected, and a valid callback MUST resolve exactly one wait — duplicate delivery MUST NOT resolve it twice.

#### Scenario: Valid callback resolves the waiting work once

- **GIVEN** work waiting for a callback with correlation id `corr-1`
- **WHEN** the system delivers a correctly signed callback for `corr-1`, and then delivers it again
- **THEN** the first delivery resolves the wait and the duplicate is acknowledged without side effects

#### Scenario: Unsigned callback is rejected

- **WHEN** a callback arrives without a valid signature or token
- **THEN** the response rejects it with an error status, the callback is not processed, and the rejection is logged with its correlation id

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
