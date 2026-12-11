# factory-observability — Spec Delta

## Purpose

Defines the observable behavior of the software factory's own agent tracing: what a factory run's specialist subagent sessions emit to the agent observability platform, how those traces are tagged and correlated with the change and stage, the credential and fail-open rules for the process-side tracing plugin, and the configuration switch that disables tracing for offline runs.

## ADDED Requirements

### Requirement: Factory runs emit subagent traces

For every factory run, the factory SHALL emit a trace to the agent observability platform tagged with the change id, the current stage, and a factory source marker. Each dispatched specialist subagent SHALL appear as its own agent observation named distinctly after its role (never a generic shared name), with that subagent's model calls and tool calls nested under it.

#### Scenario: A factory run with two subagents produces one tagged trace

- **GIVEN** a factory run for change `add-langfuse-observability` dispatches the backend-developer and test-engineer subagents
- **WHEN** the run completes
- **THEN** the observability platform shows a trace tagged with the change id, the stage and the factory source marker, containing two distinctly named agent observations (`backend-developer`, `test-engineer`), each with its own model calls and tool calls nested underneath

#### Scenario: Subagents are individually identifiable

- **GIVEN** a factory run dispatches the same subagent role twice for different tasks
- **WHEN** the trace is inspected
- **THEN** the two executions are distinguishable (distinct observation names or task-derived labels), not two identically named siblings

### Requirement: Factory traces carry run correlation

Each factory trace SHALL carry the change id and the stage it covers, so that a trace can be found from a factory log entry for that stage, and traces from different stages of the same change are filterable together.

#### Scenario: Trace found from the factory log

- **GIVEN** the factory log records that stage `build` ran for change `add-langfuse-observability`
- **WHEN** traces are filtered by the change id tag
- **THEN** the trace covering the `build` stage is among the results, and filtering by change id plus stage isolates it

### Requirement: Factory traces exclude secret values

Factory traces MUST NOT contain secret values. Where a subagent receives or uses a secret, the trace SHALL show the secret's placeholder form (for example `[secret:NAME]`) only, never the value.

#### Scenario: Secret used by a subagent is traced as a placeholder

- **GIVEN** a subagent obtains a secret through the factory's secret mechanism and uses it in a command
- **WHEN** the subagent's observation is inspected in the observability platform
- **THEN** the secret appears only as its placeholder form and the actual value appears nowhere in the trace

### Requirement: Plugin credentials resolve at startup from the secret store

The factory tracing plugin SHALL resolve observability platform credentials at plugin start from the platform secret store using the developer's local cloud profile, and SHALL hold them in memory only. Credentials MUST NOT be written to disk, to the repository, to committed environment files, or to logs, and MUST NOT appear in any emitted trace.

#### Scenario: Plugin starts with resolvable credentials

- **GIVEN** the developer's local cloud profile can read the observability secret
- **WHEN** the factory starts with the tracing plugin enabled
- **THEN** tracing is active, and no file in the repository or the plugin's working directory contains the credentials

#### Scenario: Unresolvable credentials disable tracing

- **GIVEN** the secret cannot be resolved at plugin start (no profile, no access, secret missing)
- **WHEN** the factory starts
- **THEN** the plugin logs a warning, tracing is disabled for the session, and the factory starts and runs normally

### Requirement: Plugin fails open

A failure of the tracing plugin — export error, timeout, or plugin crash — MUST NOT block, delay or alter factory execution, stage verdicts, or committed artifacts. The factory SHALL continue to completion, and the failure SHALL be recorded locally.

#### Scenario: Platform unreachable during a factory run

- **GIVEN** the observability platform is unreachable for the duration of a factory run
- **WHEN** the run proceeds through all stages
- **THEN** every stage completes with its normal verdict and artifacts, no trace export error surfaces as a stage failure, and the export failures are recorded in the local plugin log

### Requirement: Tracing is disableable by configuration

The factory SHALL allow tracing to be disabled by configuration (for example for offline or air-gapped runs). When disabled, the factory SHALL operate identically and emit no traces.

#### Scenario: Disabled configuration produces no traces

- **GIVEN** the factory is configured with tracing disabled
- **WHEN** a factory run completes
- **THEN** the run behaves identically to a traced run and no new traces appear in the observability platform
