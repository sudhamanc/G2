# factory-integration Specification

## Purpose

How Galaxy consumes the shared software factory: a pinned release, agents and commands generated from project-owned configuration and guidance, independent validation of requirements, and existing project records that stay readable across upgrades.

## Requirements

### Requirement: Reproducible project agents
The project SHALL generate all thirteen project roles and three operator commands from a pinned shared release and project-owned guidance without selecting a model.

#### Scenario: Rebuild the roster
- **WHEN** a developer checks a clean installation against the project configuration
- **THEN** the generated files match the committed files and include all three developer specialties and project skills

#### Scenario: Separate feature approvals
- **WHEN** an assignment is bound to a feature
- **THEN** another reviewer or feature cannot edit its report through the generated edit permissions and changed implementation files invalidate previous approvals

### Requirement: Continuity of delivery records
The project SHALL retain existing board and roadmap identities, archived changes, active task status, architecture decisions and historical telemetry.

#### Scenario: Inspect existing work
- **WHEN** the shared coordinator reads the project after migration
- **THEN** the previous records remain at their original paths and historical reports alone cannot authorize integration

#### Scenario: Trace a new assignment
- **WHEN** a valid new assignment includes a run identifier and a structured result
- **THEN** project and run attribution are available without changing the identity of existing traces or exposing raw handoff content

#### Scenario: Isolate unrelated activity
- **WHEN** a dispatch lacks valid assignment context
- **THEN** the tracing integration does not attach unrelated activity to a previous assignment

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
