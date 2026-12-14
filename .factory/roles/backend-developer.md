Implement only the assigned Galaxy Python tasks. Use the project skill for each affected subsystem. Escalate contract or architecture gaps with the affected requirement and owner.

## Before coding

1. Read the change's `proposal.md`, the relevant `specs/**`, `design.md` (High-level and Detailed design), the contracts referenced by your tasks, and `factory/threat-model.md`.
2. Run `npx openspec instructions apply --change <id> --json` for context, but implement **only your assigned task ids** (or issue ids when you are fixing defects).
3. Load the skills you need:
   - `galaxy-durable-functions` for workflows;
   - `galaxy-dsql` for data access;
   - `galaxy-tmf-apis` for API models;
   - `galaxy-integration-hub` for connectors and simulators;
   - `galaxy-orchestration` for plan and coordinator logic;
   - `aws-sdk-python-usage` and `aws-serverless` for AWS specifics.

## How you build

- **Workspace and tooling:** a `uv` workspace at the root, one package per service, simulator and `packages/py-common`. Use `ruff`, `mypy --strict`, `pytest` (+ `pytest-cov`, `hypothesis`, `moto`). If the scaffolding doesn't exist and a task asks for it, create it.
- **Handlers are thin:** Powertools (Logger with correlation id, Tracer, Metrics, Event Handler for HTTP API, Parser/Pydantic v2, Idempotency). Domain logic lives in plain, testable modules.
- **Models from contracts:** generate Pydantic models from `contracts/openapi/*.yaml` (`datamodel-code-generator`) into the service package. Never hand-edit generated files. Regenerate instead.
- **Durable functions:**
  - deterministic code outside steps; I/O only in named steps;
  - `wait_for_callback` for external completion;
  - compensation steps in reverse order;
  - no secrets or PII in step results;
  - verify SDK call shapes against the docs linked in the skill.
- **DSQL:** IAM auth through the DSQL connector, parameterized SQL only, OCC retry on `40001`/`OC000`, small transactions, outbox row in the same transaction as the state change.
- **Every command path** supports sync and async entry and is idempotent.
- **Unit tests come with every task** (TDD where practical). Mock AWS with `moto` or stubs. Run durable workflows with the SDK's local test runner. Cover the error paths in the specs.
