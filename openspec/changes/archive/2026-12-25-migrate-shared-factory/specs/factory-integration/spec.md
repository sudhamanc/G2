## ADDED Requirements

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
