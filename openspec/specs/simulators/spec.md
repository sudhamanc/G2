# simulators Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of the simulators: vendor-like stand-ins for every external system Galaxy integrates with — CPQ (order intake), Cosmos (OTT security and third-party fulfillment), OSO (connectivity fulfillment), NRM (billing) and the inventory sources of truth. Each simulator exposes its own vendor-style API with a published description, holds enough state to behave plausibly over a long-running order's life, and can be configured per run with latency, failure rate, callback delay and scripted scenarios — so demos and tests can exercise jeopardy, fallout and live-onboarding paths without any real system.

## Requirements

### Requirement: Vendor-like APIs per external system

Each simulated system SHALL expose an API in the style of the real vendor it stands in for (its own resource shapes, not Galaxy's TMF shapes), with a published machine-readable description of its endpoints, and the platform's integration of that system MUST work against the simulator with no code change when the simulator is later swapped for the live system.

#### Scenario: Fulfillment runs against the Cosmos simulator

- **GIVEN** the Cosmos simulator is registered as the OTT-security fulfillment system
- **WHEN** an order's fulfillment step calls it
- **THEN** the simulator accepts the call in its vendor-style shape, tracks the work, and later reports completion in its own style, which the integration maps back to a platform event

### Requirement: Configurable latency, failure rate and callback delay

Each simulator SHALL accept configuration — without redeployment — for: response latency (including slow responses), failure rate (percentage of calls rejected or errored), and callback delay (how long before an asynchronous completion callback fires, including callbacks later than the platform's polling fallback).

#### Scenario: Callback delay exercises the polling fallback

- **GIVEN** the OSO simulator is configured with a callback delay longer than the platform's callback timeout
- **WHEN** an order step waits for OSO's completion
- **THEN** the simulator eventually delivers the callback late, and the platform's polling fallback retrieves the completion in the meantime, with the order proceeding exactly once

#### Scenario: Failure rate produces fallout

- **GIVEN** the Cosmos simulator is configured with a 100% failure rate for a given operation
- **WHEN** an order step calls that operation
- **THEN** every call is rejected with a vendor-style error, and the platform records fallout for the step rather than hanging

### Requirement: Scripted scenarios

Each simulator SHALL support selecting a scripted scenario per run or per test — for example `happy-path`, `partial-failure` (some sites succeed, others fail), `timeout`, `late-callback` and `rejection-after-accept` — and the scenario SHALL deterministically control the simulator's responses for the duration of the run.

#### Scenario: Partial-failure scenario drives mixed site outcomes

- **GIVEN** the Cosmos simulator runs scenario `partial-failure` for a multi-site order
- **WHEN** fulfillment fans out per site
- **THEN** the simulator completes some sites and fails others deterministically, and the same scenario selection produces the same outcome pattern on replay

### Requirement: Stateful behavior across a long-running order

Simulators SHALL retain state between calls for the duration of a run: an accepted order or work item SHALL be retrievable by id, its status SHALL progress only through plausible transitions, and completed work SHALL remain retrievable for later status checks.

#### Scenario: Status polling after acceptance

- **GIVEN** the NRM simulator accepted a charge-start for order item `oi-9`
- **WHEN** the platform polls the charge status by its id
- **THEN** the simulator returns the current status consistent with what was accepted, and the same id remains resolvable after the polling window

### Requirement: Scenario and configuration changes need no deployment

Changing a simulator's configuration or scenario SHALL take effect for subsequent calls without redeploying the platform or the simulator, so an operator can switch a demo from happy-path to a jeopardy scenario live.

#### Scenario: Live scenario switch during a demo

- **GIVEN** an order is in flight against the OSO simulator on `happy-path`
- **WHEN** the operator switches the simulator to `timeout` mid-run
- **THEN** subsequent calls to OSO time out per the new scenario, the in-flight order raises jeopardy or fallout accordingly, and no redeployment occurred

#### Scenario: Registry swap to a live endpoint

- **GIVEN** a system is registered pointing at its simulator
- **WHEN** the registry entry is repointed to a live URL and saved
- **THEN** subsequent calls go to the live URL with no deployment, proving the simulator boundary is configuration, not code
