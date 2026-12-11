# ai-agents — Spec Delta

## ADDED Requirements

### Requirement: Every agent execution emits an observability trace

Every product agent execution (each request handled by a component agent or by the `galaxy-copilot` supervisor) SHALL emit a trace to the agent observability platform. Each trace SHALL carry a descriptive name identifying the agent and the operation, and SHALL record, for every model call, the model-profile name used, the input and output token usage, and the call latency. The trace input SHALL show the relevant user request content, not the raw arguments of every internal call.

#### Scenario: Agent answers an order status question

- **GIVEN** the order-intake agent is configured with model profile `fast`
- **WHEN** the agent handles a request "what is the status of order po-1?"
- **THEN** a trace appears in the observability platform named for the order-intake agent and this operation, recording model profile `fast`, input and output token usage, and latency for each model call, with the user message as the trace input

#### Scenario: Trace input excludes internal call arguments

- **GIVEN** an agent execution performs several internal tool calls with large arguments
- **WHEN** the resulting trace is inspected
- **THEN** the trace input contains the user's request content only, and the internal call arguments appear only within their own nested observations

### Requirement: Traces carry correlation, session and user attribution

Agent traces SHALL carry the requesting correlation id as trace metadata, plus the order id when the execution relates to an order. Multi-turn interactions with the same conversation SHALL be grouped under one session, and each execution SHALL be attributed to the user it acted for.

#### Scenario: Correlation id propagates from the API request

- **GIVEN** an API request arrives with correlation id `corr-123` and an order id
- **WHEN** the request is handled by an agent
- **THEN** the emitted trace's metadata contains `corr-123` and the order id, and the trace can be found by filtering on that correlation id

#### Scenario: Multi-turn conversation groups as one session

- **WHEN** a user holds a three-turn conversation with an agent
- **THEN** all three turns appear under a single session in the observability platform

#### Scenario: Execution attributed to the acting user

- **GIVEN** user `u-1` asks the copilot a question
- **WHEN** the agent execution completes
- **THEN** the trace records user `u-1`

### Requirement: Supervisor routing appears nested, without duplicate nodes

When the `galaxy-copilot` supervisor routes a request to a component agent, the component agent's execution SHALL appear as a nested agent observation under the supervisor's trace, containing its own model calls and tool calls. The platform MUST NOT emit duplicate sibling observations representing the same dispatch twice.

#### Scenario: Copilot routes to the order-intake agent

- **WHEN** the copilot routes "what is the status of order po-1?" to the order-intake agent
- **THEN** the trace shows the copilot agent observation with the order-intake agent observation nested inside it, the order-intake agent's tool call to the order API nested under that agent observation, and no second top-level observation for the same routing

### Requirement: Traces exclude secrets and sensitive data

Traces MUST NOT contain secret values, credentials or tokens. Where a tool input or output carries a secret reference, the trace SHALL show the reference name only. Sensitive customer data SHALL be masked or excluded according to the platform's data-handling rules before export.

#### Scenario: Tool call carrying a credential reference is masked

- **GIVEN** an agent tool call receives a payload containing a credential value
- **WHEN** the trace is inspected
- **THEN** the credential value does not appear anywhere in the trace, and only the secret reference name (placeholder form) is visible

#### Scenario: Trace scan finds no secret values

- **GIVEN** a set of traces emitted during a test run in which secrets were resolved and used
- **WHEN** the trace payloads are scanned for the secret values
- **THEN** no secret value is found in any trace payload

### Requirement: Observability credentials resolve at runtime from the secret store

The agent runtime SHALL resolve observability platform credentials (key pair and endpoint) at runtime from the platform secret store. The secret key is the authenticating credential and MUST NOT appear in trace payloads; the public key is a public identifier that cannot authenticate on its own and is excluded from that prohibition. Neither key MUST be stored in code or committed configuration, and agent configuration MUST contain no observability credential.

#### Scenario: Agent resolves credentials at startup

- **WHEN** an agent runtime starts with observability enabled
- **THEN** the observability credentials are fetched from the platform secret store at runtime, and the agent's configuration and repository contents contain no observability key

### Requirement: Tracing fails open

Observability export failures — platform unreachable, credential resolution failure, or export timeout — MUST NOT fail, refuse or block an agent request, and MUST NOT change any agent-visible state. The agent SHALL complete the request normally, and the export failure SHALL be recorded in local logs.

#### Scenario: Platform unreachable does not break the agent

- **GIVEN** the observability platform endpoint is unreachable
- **WHEN** a user asks an agent a question
- **THEN** the agent answers normally with its usual response, and a local log records the failed trace export

#### Scenario: Credential resolution failure disables tracing for the run

- **GIVEN** the secret store cannot be reached at agent startup
- **WHEN** the agent handles requests
- **THEN** the agent runs untraced, a warning is logged locally, and every request completes normally

### Requirement: One shared tracing foundation for all agents

The platform SHALL provide a single shared tracing foundation that every agent consumes, so that an agent becomes observable by adopting the foundation without writing per-agent tracing code. The foundation SHALL support disabling tracing by configuration; when disabled, agents SHALL run normally and emit no traces.

#### Scenario: New agent is traceable without tracing code

- **GIVEN** a newly built component agent adopts the shared tracing foundation
- **WHEN** the agent handles a request
- **THEN** a trace meeting the requirements above is emitted, and the agent contains no tracing-specific code of its own

#### Scenario: Tracing disabled by configuration

- **GIVEN** tracing is disabled in the agent's configuration
- **WHEN** the agent handles a request
- **THEN** the request completes normally and no trace is emitted
