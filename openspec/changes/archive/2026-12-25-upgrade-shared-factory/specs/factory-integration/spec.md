# Spec Delta

## Purpose

Validate a delivery request independently and preserve the provenance of reusable corrections.

## ADDED Requirements

### Requirement: Independent intent validation

The delivery system SHALL require a separate read-only validator to challenge the proposed behavior against a project-owned statement of intent before building. It SHALL bind tests and both reviews to that decision.

#### Scenario: Unsupported proposal

- **WHEN** the author attempts self-approval, a claim is unresolved, or independent evidence is missing
- **THEN** build selection for the affected feature is blocked

#### Scenario: Supported proposal

- **WHEN** the assigned validator supplies a counterexample and evidence supporting reachability, preconditions, downstream controls, scope and alternatives
- **THEN** the feature can proceed through the remaining gates while the decision and inputs stay current

#### Scenario: Validation changes during testing

- **WHEN** the submitted proposal, scenarios or independent source changes, or a replacement validation passes
- **THEN** a test under the former decision cannot satisfy either review or integration

### Requirement: Review lesson provenance

The coordinator SHALL expose verified review corrections as suggestions for human evaluation, with their recipient, cue, action and cited evidence. A suggestion MUST NOT modify role instructions, permissions or approval rules.

#### Scenario: Repeat submission

- **WHEN** a correction for the same reviewer-confirmed closure and recipient is submitted twice
- **THEN** the dashboard shows only one suggestion for that closure and recipient

#### Scenario: Withdrawn support

- **WHEN** the original review is reopened or the operator withdraws the lesson
- **THEN** the next inspection shows a retracted record and the original work history remains available
