# Galaxy 2.0

Galaxy 2.0 is a TMF-standards order management system (OMS) for a Cable/Telco
company's complex managed enterprise orders — long-running, multi-site,
amendable, and open for months or years. It is a single pane of glass across
order capture, catalog-driven orchestration, fulfillment, billing and
source-of-truth updates. It is an *art-of-the-possible showcase*, built by the
opencode software factory in this repo, deployed on AWS as fully serverless
infrastructure. No external system (CPQ, Cosmos, OSO, NRM, inventories) is
wired for real: realistic simulators stand in for each, and the platform must
be able to onboard a live system during a demo through configuration alone.

Read [`AGENTS.md`](AGENTS.md) first: it is the single source of truth for
architecture, constraints and engineering standards.

## Current build status

The platform foundation is being delivered first (roadmap:
[`docs/roadmap/platform-foundations.md`](docs/roadmap/platform-foundations.md)).
Nothing beyond the foundation is delivered yet — the table below is the honest
state as of this writing:

| Area | State |
|---|---|
| Platform baseline (CDK dev environment, us-east-2, health endpoint, smoke test, repo tooling) | **Built, deployed, archived** — live health endpoint at `https://8f2fqw6wx6.execute-api.us-east-2.amazonaws.com/health` (see `infra/cdk-outputs.dev.json`) |
| `galaxy_common` shared library (`packages/py-common`) + sample handler (`services/sample-handler`) | **Built, tested, archived** — correlation-aware logging, TMF base models, DSQL access with OCC retry, transactional outbox, idempotency, secret hygiene |
| Identity & access (`services/identity-access`: Cognito PKCE + M2M, Verified Permissions/Cedar, PM-to-customer assignment) | **Built, tested, reviewed** — deploy to dev in progress |
| Event hub (TMF688: EventBridge bus, SQS+DLQ, outbox sweeper, DLQ redrive) | **Planned** — next change |
| Agent observability (Langfuse tracing foundation + factory tracing plugin) | **Built** — `packages/agent-tracing` (shared foundation, zero per-agent tracing code) + `.opencode/plugins/galaxy-factory-tracing/` (factory-run traces); the agents themselves are not built yet — the reference adoption example proves the contract |
| Order-walking skeleton (CPQ simulator → product ordering → orchestration → simulated fulfillment → status in UI) | **Planned** — the next initiative, riding on the four foundation changes |
| Remaining §2.1 components (catalog, ordering, orchestration, integration hub, …) | **Not built** — components not yet built carry planned-baseline specs in [`openspec/specs/`](openspec/specs/); each is delivered by its own factory run, and delivered behavior is specified there as changes archive |

## Architecture at a glance

Each component is a deployable unit with a REST API (OpenAPI), events, MCP
tools and an ADK agent. The full component map, the catalog-driven
orchestration design (§2.2), the integration framework (§2.3) and the events
model (§2.4) live in [`AGENTS.md`](AGENTS.md) §2; the detailed architecture
brief is being written at
[`docs/architecture/architecture-brief.md`](docs/architecture/architecture-brief.md).

| Component | Responsibility | TMF APIs |
|---|---|---|
| `product-catalog` | Product specs, characteristics, versions, lifecycle | TMF620 |
| `service-catalog` | CFS/RFS specs, decomposition rules, fulfillment patterns | TMF633 |
| `product-ordering` | Accept orders from CPQ (sync + async), validate, revisions, cancellation | TMF622, TMF679 |
| `service-ordering` | Decompose product orders into service orders | TMF641 |
| `orchestration` | Build the plan, plan coordinator, plan-item durable executions, jeopardy, fallout | TMF701 |
| `integration-hub` | System registry, connectors, callbacks, mappings, live onboarding | TMF652 / TMF640 |
| `inventory-sync` | Update product/service/resource inventory sources of truth | TMF637/638/639 |
| `party-account` | Customer, party, billing-account references | TMF629, TMF632, TMF666 |
| `billing-bridge` | NRM integration: billing account, activation, charge start/stop | TMF666 / TMF678 |
| `project-management` | Customer projects, sites, milestones, RAID, status reports | TMF701, TMF697, TMF646 |
| `event-hub` | TMF688 hub/listener registration, event bus, outbox sweeper, DLQ redrive | TMF688 |
| `model-registry` | Bring-your-own-model profiles, secret references, agent bindings | internal |
| `identity-access` | Cognito, roles, Cedar policies, PM-to-customer assignment | TMF672 |
| `apps/project-portal` | UI for customer project managers | — |
| `apps/studio` | UI for catalog, workflows, integrations, operations, admin | — |
| `agents/*` | ADK agents, one per component, plus the `galaxy-copilot` supervisor | — |
| `simulators/*` | CPQ, Cosmos, OSO, NRM and inventory simulators | — |

The heart of the system is **catalog-driven orchestration**: a product order
is validated against the published catalog, decomposition rules and
fulfillment patterns expand it into an orchestration plan of plan items, and
each plan item runs as its own Lambda Durable Functions execution (weeks long,
never years) calling target systems through the integration hub. The plan
coordinator is a plain event-driven Lambda — no execution lives at order
level, so orders can stay open longer than 12 months. New products need
catalog data and patterns, not code.

**Events** ride an EventBridge custom bus as the TMF688 hub: CloudEvents 1.0
envelopes written transactionally via an outbox, one SQS queue + DLQ per
consumer, idempotent consumers, and layered retry ownership (durable step
retries, SQS redrive, fallout tasks — never two at once).

**Agent observability** traces every AI execution to Langfuse Cloud US:
product agents adopt one shared foundation (`packages/agent-tracing` — one
`setup_tracing` call at startup, `run_agent` as the only entry point, zero
per-agent tracing code: correlation-seeded trace ids, token usage and
latency, session and user attribution, fail-closed secret masking,
fail-open export),
and the software factory's own subagent runs are traced process-side by the
local opencode plugin `.opencode/plugins/galaxy-factory-tracing/` (one tagged
trace per change+stage, subagents as distinctly named observations). Both
halves share one secret (`galaxy/langfuse` in Secrets Manager, resolved at
runtime, in memory only) and one Langfuse project, tag-distinguished. See
[`packages/agent-tracing/README.md`](packages/agent-tracing/README.md) and
[`docs/demo/add-langfuse-observability.md`](docs/demo/add-langfuse-observability.md).

## Repository tooling

The repo is a two-language workspace:

- **Python** — a [uv](https://docs.astral.sh/uv/) workspace. Members are
  discovered by glob (`services/*`, `agents/*`, `simulators/*`,
  `packages/py-common`); a new folder with a `pyproject.toml` is picked up
  automatically, no config change. Dev tools (ruff, mypy, pytest) come from
  the root dev dependency-group.
- **TypeScript** — npm workspaces (`infra`, `apps/*`, `packages/ui-kit`,
  `packages/api-clients`). Each workspace defines its own `lint` /
  `typecheck` / `test` scripts.

Prerequisites: Node ≥ 22.20, [uv](https://docs.astral.sh/uv/) with Python
3.13. First-time setup:

```bash
npm install    # root + npm workspaces
uv sync        # Python workspace venv + dev tools
```

### Root commands

All commands run from the repo root. `scripts/workspace-tasks.mjs` discovers
workspaces by scanning for marker files (`pyproject.toml` / `package.json`),
runs **every** workspace (no fail-fast), names each failing workspace and
echoes the failing lines, and exits 1 if any failed.

| Command | What it does |
|---|---|
| `npm run lint` | Per Python workspace: `ruff check .` + `ruff format --check .`. Per TS workspace: its `lint` script. |
| `npm run typecheck` | Per Python workspace: `mypy --strict src`. Per TS workspace: its `typecheck` script. |
| `npm run test` | Per Python workspace: `pytest -q`. Per TS workspace: its `test` script. |
| `npm run check` | The one-command repository gate: `lint` + `typecheck` + `test` across all workspaces. |
| `npm run infra:check` | `check` + `cdk synth` — the compliance gate: region-confinement and required-tags aspects plus cdk-nag must report zero findings. Run before every deploy. |
| `npm run smoke` | Post-deploy smoke test (`scripts/smoke-test.mjs`): reads the health URL from `infra/cdk-outputs.dev.json` (or takes it as the first argument) and polls `GET /health` until HTTP 200 with `status: "ok"` and a non-empty `version`, or timeout. Exit 0 healthy, 1 not healthy, 2 usage/config error. Tunables: `SMOKE_TIMEOUT_S` (default 120), `SMOKE_POLL_INTERVAL_S` (default 5). A URL guard accepts only `https://*.execute-api.us-east-2.amazonaws.com` unless `--allow-url` is passed (local testing only). |

### Additional test suites

Two root-level suites live outside the component workspaces and are run with
their own commands:

```bash
node --test tests/scripts/                                # smoke-script tests (node:test)
uv run --with schemathesis pytest tests/contract -q       # contract test vs contracts/openapi/health.yaml
```

## Demo

The platform's story is told in four acts (full narrative in
[`docs/roadmap/platform-foundations.md`](docs/roadmap/platform-foundations.md)):

1. **The platform stands up** — `cdk deploy` brings up the dev environment in
   us-east-2 and the smoke test hits a live health endpoint. The first proof
   the pipeline works end to end.
   → [`docs/demo/add-platform-baseline.md`](docs/demo/add-platform-baseline.md)
2. **The conventions are real** — a sample handler built on `galaxy_common`
   shows structured logs with correlation ids, TMF-shaped errors and an
   idempotent duplicate request returning the original result.
   → [`docs/demo/add-py-common-library.md`](docs/demo/add-py-common-library.md)
3. **Identity and access** — a user signs in through Cognito (PKCE), a
   customer PM sees only their assigned customer's data (Cedar policy), a
   forbidden request is rejected with the TMF error model, an admin flips a
   PM's assignment live with no redeploy, and an M2M system obtains a
   client-credentials token.
   → [`docs/demo/add-identity-access.md`](docs/demo/add-identity-access.md),
   driven by [`scripts/demo-identity-access.py`](scripts/demo-identity-access.py)
4. **The event backbone** — a listener is registered against the TMF688 hub,
   an event is published on the bus, the consumer receives it, and a
   deliberately failing message lands on the DLQ and is redriven. *(planned —
   `add-event-hub`)*

The foundation's payoff is proven by the very next initiative: the order
walking skeleton (CPQ simulator → product ordering → orchestration →
simulated fulfillment → status in UI).

## Documentation map

| Path | Contents |
|---|---|
| [`AGENTS.md`](AGENTS.md) | Single source of truth: architecture (§2), OpenSpec workflow (§3), factory (§4), tech stack (§5), standards (§8) |
| [`openspec/`](openspec/) | Specs and changes (OpenSpec). `openspec/specs/` holds delivered capability specs and planned-baseline specs for components not yet built; `openspec/changes/` holds active and archived changes |
| [`docs/roadmap/`](docs/roadmap/) | Initiative roadmaps, e.g. [platform-foundations](docs/roadmap/platform-foundations.md) |
| [`docs/architecture/`](docs/architecture/) | Architecture brief and diagrams (being written) |
| [`docs/adr/`](docs/adr/) | Architecture decision records (created as changes require them) |
| [`docs/runbooks/`](docs/runbooks/) | Operational runbooks (e.g. [deploy-dev](docs/runbooks/deploy-dev.md)) |
| [`docs/demo/`](docs/demo/) | Demo scripts per change |
| [`CHANGELOG.md`](CHANGELOG.md) | One entry per change, newest first |

## Where things live

| Path | Contents |
|---|---|
| `infra/` | CDK app — one stack per component group, us-east-2. See [`infra/README.md`](infra/README.md) |
| `services/<component>/` | Python Lambda services: [`health`](services/health/README.md), [`identity-access`](services/identity-access/README.md), [`sample-handler`](services/sample-handler/README.md) |
| `packages/py-common/` | `galaxy_common` shared library. See [`packages/py-common/README.md`](packages/py-common/README.md) |
| `contracts/` | OpenAPI / AsyncAPI contracts |
| `scripts/` | Workspace task runner, smoke test, demo scripts |
| `tests/` | Root-level test suites (smoke-script tests, contract tests) |