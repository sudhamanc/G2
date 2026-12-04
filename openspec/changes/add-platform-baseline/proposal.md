# Proposal

## Why

Every later change in the platform-foundations initiative (and the order walking skeleton after it) needs a deploy target and a repo that builds and tests in one command. Today the repo has no infrastructure app, no workspace tooling and nothing deployed, so no component can be built against a real dev environment or proven end to end. This change stands up that baseline: a cost-minimal dev environment in us-east-2 with a live health endpoint as the first smoke-test target, plus the Python and TypeScript workspace tooling every subsequent change inherits.

## What Changes

- Create the infrastructure app skeleton: a single CDK (TypeScript) app under `infra/` with a one-stack-per-component-group layout, deploying to the `dev` environment in us-east-2 only (AGENTS.md §5/§7).
- Apply mandatory environment tagging (`project=galaxy`, `env=dev`, `component=<component>`) to every deployed resource, and enforce it together with an automated compliance scan (`cdk-nag`) that must report zero findings before deploy.
- Deploy one minimal workload: a health-check Lambda handler behind an HTTP endpoint, serving as the smoke-test target and the first proof the pipeline works end to end.
- Wire repo tooling so every later change builds and tests in one command: a `uv` workspace for Python (`services/`, `packages/py-common/`, `agents/`, `simulators/`), npm workspaces for TypeScript (`infra/`, `apps/`, `packages/ui-kit/`, `packages/api-clients/`), and root `lint` / `typecheck` / `test` scripts that pick up new component folders automatically.
- Add a post-deploy smoke-test script that polls the health endpoint until it answers, as the deploy gate for this and future changes.

## Capabilities

### New Capabilities

- `platform-baseline`: Observable behavior of the dev-environment baseline — single-step deploy outcome and idempotency, region confinement, resource tagging, the compliance gate, the health-check endpoint's responses, the cost-minimal idle footprint, and the repo tooling contract (one-command build/test across all workspaces). This is shared platform infrastructure, not a §2.1 component capability; the spec path records its behavior so later changes can be validated against it.

### Modified Capabilities

None — no existing specs (the project has no archived capabilities yet).

## Impact

- **TMF APIs touched:** none. The health endpoint is an internal smoke-test target, not a TMF resource; no TMF622/TMF641-style contract is introduced here.
- **Contracts:** creates `contracts/openapi/` and `contracts/asyncapi/` folders' first content only insofar as the health endpoint needs a minimal OpenAPI description; no TMF contracts.
- **Events:** none emitted or consumed (the event bus arrives in `add-event-hub`).
- **Data:** no data tables (DSQL arrives with later changes).
- **UIs:** none.
- **Agents/MCP tools:** none.
- **Simulators:** none.
- **New folders:** `infra/` (CDK app, one stack per component group), the first `services/` handler skeleton, root tooling config (`pyproject.toml` workspace, npm workspaces), `scripts/` (smoke test).
- **Downstream:** every later change deploys into this baseline and builds through its tooling; the smoke-test script becomes the deploy gate.

## Out of scope

- Cognito, Verified Permissions and any authentication (change `add-identity-access`).
- Event hub, EventBridge bus, SQS/DLQ, outbox (change `add-event-hub`).
- The `galaxy_common` library (change `add-py-common-library`).
- DSQL, S3, AppSync, API clients, UIs, agents, simulators, and any §2.1 component.
- Production or multi-environment deployment; only `dev` is in scope.

## Assumptions

- The health endpoint is intentionally unauthenticated for smoke testing; real authentication is introduced in `add-identity-access` and the endpoint's exposure will be revisited then.
- The designated region is us-east-2 with AWS CLI profile `aws-toolkit`; credentials are assumed valid (an expired login blocks the deploy stage, not this change's artifacts).
- "One stack per component group" means the baseline creates a single baseline stack; later changes add stacks into the same app without restructuring it.
- The repo is greenfield: this change defines the workspace layout and root scripts that later changes fill in, rather than migrating existing code.
- Idle cost must stay near zero: the baseline contains no always-on or hourly-charged resources (AGENTS.md §7).
- Deployment approval (`cdk deploy` permission prompt) remains a human approval point per AGENTS.md §4.4.

## Demo story

A viewer runs one deploy command and watches the dev environment come up in us-east-2: the compliance scan reports zero findings, every resource carries `project=galaxy` / `env=dev` / `component` tags, and the smoke test hits the live health endpoint and gets a 200 — the first proof the whole pipeline works end to end. Re-running the deploy reports no changes, showing the baseline is stable. Then a single root command lints, type-checks and tests every workspace, proving every later change can build and test in one command.
