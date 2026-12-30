# The Galaxy Software Factory

Galaxy 2.0 is built by an **automated SDLC pipeline of opencode agents** — the
software factory. You give it a high-level requirement; it drives the work
through OpenSpec requirements, independent validation, design, threat modeling, planning, build, test,
review, docs, deployment and archive by handing off to specialist subagents.
The human stays in the loop at approval points (deploys, escalations) and can
watch everything on the [collaboration board](#collaboration-board).

This doc covers the factory itself. The authoritative rules live in
[`AGENTS.md`](../AGENTS.md) §3 (OpenSpec) and §4 (the factory); this page is
the readable guide.

---

## Switch an existing checkout

1. Stop scheduling on the previous director. Drain outstanding writers, record unresolved approvals and inspect uncommitted records in every checkout. Never copy active control databases, leases or verification receipts.
2. From a trusted Galaxy root with Node 24.5+ and Galaxy's normal dependencies installed, install the pinned [Factory](https://github.com/sudhamanc/factory/tree/9b48189f1285d3f562b99a63e783f0340797a222) separately. Repeat the install in each new worktree.

```bash
npm ci --prefix .factory --ignore-scripts
node .factory/verify.mjs
node scripts/factory-dashboard.mjs
```

3. Open http://localhost:4711 and check a completed roadmap row, an archived log and the active change. Start a fresh OpenCode session. Keep the [Galaxy tracing plugin](../.opencode/plugins/galaxy-factory-tracing/README.md) installed exactly once. See [historical nested replies](runbooks/factory-command-center.md#historical-nested-replies) for the ten replies that the shared dashboard groups incompletely. Older traces remain available in Langfuse. Only the tagged subset appears in the shared reader.
4. Preserve the unfinished `add-factory-command-center` work. Review its existing task list and reconcile completed work with the owner before adding literal targets and verification clauses. Obtain independent validation, re-test and obtain both reviews before integration. Never convert older verdicts to approval receipts. Existing unscoped changes consume exclusive capacity. Close or scope them deliberately before adding unrelated work.
5. Use `npm run board:ui` only for historical inspection with the shared dashboard stopped. Never use both control systems to dispatch work. To roll back, drain new runs, preserve every working tree and use a separate checkout of the previous reviewed revision. Restore a single coordinator only after reconciling all active assignments.

## Generate and upgrade

The project CLI below is `node .factory/node_modules/software-factory/bin/software-factory.mjs` from the Galaxy root. The isolated [.factory package](../.factory/package.json) pins the source commit. Its lockfile verifies the downloaded archive. No global link is needed.

Edit [role guidance](../.factory/roles/) or [project configuration](../.factory/config.json), then run the project CLI with `sync` followed by `node .factory/verify.mjs`. Review generated changes. For upgrades, change the immutable revision in the package, refresh the tool lock with `npm install --prefix .factory --ignore-scripts`, review the diff, and repeat generation and verification. Compare tracing inputs with Galaxy's plugin before switching versions. Keep the shared plugin disabled.

In each assigned checkout use `sync --change <id>` only on `change/<id>`. Verify with `sync --change <id> --check` and open a fresh session. Run neutral `sync` before staging. Never commit change-specific permissions or local state. Protect the canonical [architecture brief](architecture/architecture-brief.md) and [ADRs](adr/).

## Running it

| Command | What it does |
|---|---|
| `/factory <high-level requirement>` | Plans the work with you, then starts features that each run the full pipeline: scope → requirements → independent validation → HLD → LLD → threat model → plan → build → test → review → docs → deploy → archive |
| `/factory-resume <change-id>` | Resumes from the last stage recorded in `openspec/changes/<id>/factory/log.md` |
| `/factory-status` | Read-only status of the roadmap, changes and factory logs |
| `/factory-intake <idea>` | Interviews you and records confirmed requirements. Starts no work |
| `/factory-diagnose <change-id>` | Explains a run from its records. Read-only |

Add `--checkpoint plan` to a `/factory` requirement to pause for human approval
after planning (default: fully automatic).

Talk to the `coordinator` agent. It is the default in this project. It answers
questions, investigates problems, plans features and starts them after you
approve. Each started feature gets its own `factory` agent, which dispatches
the specialists and records every stage in the change's factory log. Neither
writes product code.

### Models

The model you choose in OpenCode is the coordinator's. Features run on the one
model saved as `model` in [.factory/config.json](../.factory/config.json),
currently DeepSeek V4.1 Flash at high effort. With the project CLI:

- `model` shows the setting and what each feature runs on.
- `model set <provider/model#variant>` checks that the model answers, then saves it for new features. Add `--running` for running features too, or `--feature <id>` for one.

### Supervision

`launch` starts ready features and supervises them. `supervise --background`
runs supervision without a terminal, `supervise --stop` ends it, and
`supervise --once` shows where each feature stands. With `--continue <roadmap>`
it also releases merged features and starts the next ones. That is off by
default. Agents in a feature are refused folders outside their checkout instead
of waiting for an answer.

---

## Pipeline stages

A change moves through these stages, each owned by one agent and recorded in
`openspec/changes/<id>/factory/log.md`:

```mermaid
flowchart LR
  scope --> requirements --> validation{Independent validation}
  validation -->|Revise| requirements
  validation -->|Pass| hld --> lld --> threat --> plan --> build
  build --> test
  test --> code[Code review] & security[Security review]
  code & security --> evidence{Both pass on current files?}
  evidence -->|No| build
  evidence -->|Yes| docs
  docs -->|Files changed| test
  docs -->|Verified| release[Release gate] --> archive
```

| Stage | Owner | Output |
|---|---|---|
| Scope / requirements | `product-analyst` | `proposal.md`, spec deltas in `specs/<capability>/spec.md` |
| Validate spec | `spec-validator` | Counterexample and evidence for five checks |
| HLD | `solution-architect` | `design.md` (HLD part), ADRs in `docs/adr/` |
| LLD | `technical-designer` | `design.md` (LLD part), contracts in `contracts/` |
| Threat model | `security-reviewer` | `factory/threat-model.md` |
| Plan | `delivery-planner` | `tasks.md` (ordered, owner-tagged, verifiable) |
| Build | `backend-developer`, `frontend-developer`, `agent-developer`, `devops-engineer` | code in `services/`, `apps/`, `agents/`, `infra/` |
| Test | `test-engineer` | tests + `factory/test-report.md` (traceability matrix) |
| Review | `code-reviewer`, `security-reviewer` | `factory/review-code.md`, `factory/review-security.md` |
| Docs | `tech-writer` | READMEs, `docs/**`, `docs/demo/*`, CHANGELOG |
| Deploy when configured | `devops-engineer` | dev deploy + smoke tests, `factory/deploy-report.md` |
| Archive | factory | change archived; main specs updated |

Build⇄test is capped at **3 cycles** and build⇄review at **2 cycles** per
change; beyond that the factory escalates to the human.

---

## Agent roster

| Agent | Persona | Stage | Writes |
|---|---|---|---|
| `coordinator` (primary) | The agent you talk to | Intake, scope, starting and following features | `docs/roadmap/*`, the factory model |
| `factory` (primary) | Director of one feature | Requirements to merge | `openspec/changes/<id>/factory/log.md` |
| `product-analyst` | Product owner / business analyst | Scope, Requirements | `docs/roadmap/*`, `proposal.md`, `specs/**` |
| `spec-validator` | Independent requirements reviewer | Validate spec | Read-only |
| `solution-architect` | Solution architect | HLD | `design.md` (HLD part), `docs/adr/*` |
| `technical-designer` | Lead engineer | LLD | `design.md` (LLD part), `contracts/**` |
| `security-reviewer` | AppSec engineer | Threat model, Security review | `factory/threat-model.md`, `factory/review-security.md` |
| `delivery-planner` | Tech lead / scrum master | Plan | `tasks.md` |
| `backend-developer` | Python engineer | Build | `services/**`, `packages/py-common/**`, `packages/fulfillment-dsl/**`, `simulators/**` |
| `frontend-developer` | React engineer | Build | `apps/**`, `packages/ui-kit/**`, `packages/api-clients/**` |
| `agent-developer` | AI engineer | Build | `agents/**`, MCP/AgentCore Gateway config, eval sets |
| `devops-engineer` | DevOps / release engineer | Build (infra), Deploy | `infra/**`, scripts, `factory/deploy-report.md` |
| `test-engineer` | SDET / QA | Test | tests only, `factory/test-report.md` |
| `code-reviewer` | Staff engineer | Review | `factory/review-code.md` |
| `tech-writer` | Technical writer | Docs | `docs/**`, READMEs, `docs/demo/*` |

Agent files never pin a model. See [Models](#models). Each agent's write scope is enforced by opencode permissions: agents
never edit outside their scope.

---

## Independent validation and lessons

Before design, supply the original goal and a project Markdown document that independently establishes it. For example, a written cancellation policy can distinguish acknowledgment from fulfillment. Include that source in the approved base. A copy of the proposal cannot establish intent.

In the feature checkout, run the project CLI with `validation digest <id> <source.md>`. The director assigns the hashes to a fresh `spec-validator`. The validator tries a counterexample and documents reachability, preconditions, downstream controls, scope and alternatives. Return contradictions to the analyst and escalate missing evidence.

On resume, run `validation check <id>`. A missing or stale decision requires a new validation. The test engineer checks the assigned key (`validationRun`) before preparing tests and again after testing. Replacing the decision invalidates previous tests and both reviews. Existing archived work needs no backfill.

After integration, the director can save a cue, a proposed action and a cited file from a review that its author verified and closed. Open **Insights → Lessons** in the coordinator to filter by recipient and inspect the source thread. Use `lessons list` to record withdrawals after a source is reopened or changed. Review suggestions manually. Keep private customer data and credentials out of lessons.

## Handoff protocol

The director registers one UUID, stage, role, attempt and assignment per run. Every specialist returns the JSON block in its generated instructions. The director validates that block on standard input with `handoff <expected-uuid>`. Only the director checks off verified tasks. A hold, mismatched assignment or stale evidence stops that handoff.

The test engineer records a digest and receipt. Parallel reviewers must use the same digest and receipt. After a fix, repeat tests and both reviews. Run `evidence check <id>` before archive and integration. See [AGENTS.md §4](../AGENTS.md#43-handoff-protocol) for verdicts and escalation.

## Collaboration board

Use the project CLI's `board` subcommand. Keep the existing `.opencode/board/messages/` files. New control history lives in `.factory/state/`. Keep the previous control store in place and do not reuse its leases. See the [command center runbook](runbooks/factory-command-center.md).

### Message kinds

| Kind | Icon | Meaning |
|---|---|---|
| `question` | ❓ | Clarification needed |
| `challenge` | ⚔️ | Disagreement with an assumption in an input artifact — cite the artifact and the assumption |
| `red-flag` | 🚩 | Risk or defect found outside your own task |
| `answer` | ✅ | In-thread response |
| `decision` | ⚖️ | Arbitration, usually by the factory or a contract/design owner |
| `status` | 📣 | Stage transitions, posted by the factory |
| `review-request` | 🔍 | A developer/test engineer asks the next downstream agent to review |
| `message` | 💬 | Anything else |

### CLI commands

```bash
node .factory/node_modules/software-factory/bin/software-factory.mjs board post   --author <agent> --kind <kind> --subject <s> \
    [--body <b> | --body-file <f>] [--thread <id>] [--refs <a,b>] [--to <agent[,agent]>]
node .factory/node_modules/software-factory/bin/software-factory.mjs board reply  --id <root-id> --author <agent> [--kind <kind>] [--body <b>]
node .factory/node_modules/software-factory/bin/software-factory.mjs board list   [--kind <kind>] [--thread <id>] [--open] [--limit <n>] [--json]
node .factory/node_modules/software-factory/bin/software-factory.mjs board threads [--open] [--to <agent>] [--json]
node .factory/node_modules/software-factory/bin/software-factory.mjs board show   <id> [--json]
node .factory/node_modules/software-factory/bin/software-factory.mjs board verify <id> --by <raiser>
node .factory/node_modules/software-factory/bin/software-factory.mjs board close <id> --by <raiser>
```

`--to <agent>` (or a subject prefixed `@<agent>:`) addresses a message to a
specific agent.

### Obligations

- **Before starting a stage**, read open threads relevant to your inputs
  (`board threads --open --to <agent> --change <id> --run <uuid>` plus forwarded threads); an unanswered challenge or red flag on your inputs is
  yours to address.
- **Raise, don't work around:** if you disagree with an assumption in a design,
  contract, task or another agent's output — or find a risk your task doesn't
  cover — post a `challenge` or `red-flag` with refs. Never silently code
  around it.
- **Answer in-thread** when you address a question or challenge, citing
  commits/artifacts. The addressed agent or the factory must reply before the
  stage's handoff is accepted.
- **A challenge does not stop work** unless its severity is blocker — then the
  factory arbitrates with a `decision` reply.
- **Reviewers** post advisory messages for minor findings and nits. Verify each major or blocking fix in-thread before PASS. **Developers and test-engineer** post a
  `review-request` to the next downstream agent at the end of each task.

---

## OpenSpec workflow

Every major change is spec-driven through **OpenSpec** (pinned in
`package.json`; always run the CLI as `npx openspec …`):

- **Major** (requires an OpenSpec change before any code): a new component,
  capability, API, event, UI screen or agent; any change to an API or event
  contract, data model, fulfillment-pattern DSL or orchestration behavior; a
  new integration or connector type; infrastructure or architecture changes;
  anything security-relevant; cross-component refactors.
- **Minor** (no change needed): typo fixes, docs-only edits, dependency patch
  bumps, and bug fixes that restore behavior already in a spec (add a
  regression test).

Artifacts per change: `proposal.md` → `specs/<capability>/spec.md` deltas →
`design.md` → `tasks.md`, with factory records in
`openspec/changes/<id>/factory/`. Specs state observable behavior with
SHALL/MUST and at least one `#### Scenario:` (WHEN/THEN) per requirement —
never classes, libraries or frameworks.

```bash
npx openspec new change <id>
npx openspec instructions <artifact> --change <id> --json
npx openspec status --change <id> --json
npx openspec validate <id> --strict
npx openspec archive <id> --yes
```

Large initiatives are split into several changes in a roadmap at
`docs/roadmap/<initiative>.md` and delivered in dependency order. Use disjoint worktrees for independent features. Every unfinished row needs literal `Writes` paths, or `exclusive` when it must run alone. Run `dispatch <initiative> --check` to list rows that block a claim. An old unfinished change also blocks claims until it is archived, added to a roadmap or set aside with `park <id>`. Row 19 in the stakeholder roadmap stays blocked until the owner identifies which roadmap contains prerequisite 4. `openspec/specs/` holds delivered capability specs plus planned-baseline
specs for components not yet built; only archiving updates the main specs.

---

## Human approval points

`autoApprove` is `true` in [.factory/config.json](../.factory/config.json), so the director commits, pushes, creates worktrees and opens and merges PRs without a prompt once their gates pass. Commands that delete files, branches or GitHub data, and force pushes, are refused. The gate order is an instruction to the director, so protect `main` on GitHub with required checks. To review each Git write, set it to `false`, update [AGENTS.md §8.8](../AGENTS.md#88-git) and run `sync`.

Dev releases run without a prompt through one command, `node scripts/release.mjs apply --target=dev`, set under `deployment` in [.factory/config.json](../.factory/config.json). It checks the AWS session, refuses a branch that is behind `main` or lacks what dev already runs, deploys the changed stacks and runs the smoke test. It stops before deleting or replacing a live resource or adding a standing charge. Use `preview` instead of `apply` to see the plan without changing anything. A teardown needs a person in a terminal. To turn releases off, set `stages.deploy` to `false` and run `sync`. Start fresh OpenCode sessions after either change, because running sessions can keep their old permissions.

- **Permission prompts** for `cdk deploy` / `cdk destroy`, mutating `aws` CLI
  commands (enforced in `opencode.jsonc`). `git push`
  also asks in sessions outside the Factory.
- **BLOCKED escalations** — when an agent needs a decision it cannot make
  (expired AWS credentials, spend-limit pauses, arbitration of blocker
  challenges, loop-limit exhaustion).
- **At the end of any factory run that deployed resources**, the human decides
  whether to keep them or clean them up to save cost.
- `--checkpoint plan` pauses the pipeline for human approval after planning.

---

## Knowledge skills

Agents load domain skills with the `skill` tool when work touches their area
(they live in `.opencode/skills/`):

| Skill | Load when |
|---|---|
| `galaxy-tmf-apis` | Writing specs, contracts or code for any TMF resource or event |
| `galaxy-orchestration` | Decomposition, fulfillment patterns, plans, coordinator, jeopardy, fallout, amendments |
| `galaxy-durable-functions` | Lambda Durable Functions code |
| `galaxy-dsql` | Designing tables or data-access code |
| `galaxy-integration-hub` | Connectors, registry, mappings, callbacks, simulators, live onboarding |
| `galaxy-adk-agents` | ADK agents, MCP tools, model profiles, evals |
| `galaxy-ui` | Project Portal or Galaxy Studio work |
| `galaxy-testing` | Writing tests, traceability, test reports |
| `galaxy-aws-deploy` | CDK infrastructure, deploys, smoke tests, cleanup |
