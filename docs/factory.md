# The Galaxy Software Factory

Galaxy 2.0 is built by an **automated SDLC pipeline of opencode agents** — the
software factory. You give it a high-level requirement; it drives the work
through OpenSpec planning, design, threat modeling, planning, build, test,
review, docs, deployment and archive by handing off to specialist subagents.
The human stays in the loop at approval points (deploys, escalations) and can
watch everything on the [collaboration board](#collaboration-board).

This doc covers the factory itself. The authoritative rules live in
[`AGENTS.md`](../AGENTS.md) §3 (OpenSpec) and §4 (the factory); this page is
the readable guide.

---

## Running it

| Command | What it does |
|---|---|
| `/factory <high-level requirement>` | Runs the full pipeline: scope → requirements → HLD → LLD → threat model → plan → build → test → review → docs → deploy → archive |
| `/factory-resume <change-id>` | Resumes from the last stage recorded in `openspec/changes/<id>/factory/log.md` |
| `/factory-status` | Read-only status of the roadmap, changes and factory logs |

Add `--checkpoint plan` to a `/factory` requirement to pause for human approval
after planning (default: fully automatic).

The orchestrator is the `factory` agent (`.opencode/agents/factory.md`, mode:
primary). It never writes product code itself — it dispatches specialists and
records every stage in the change's factory log.

---

## Pipeline stages

A change moves through these stages, each owned by one agent and recorded in
`openspec/changes/<id>/factory/log.md`:

```mermaid
flowchart LR
  scope --> requirements --> hld --> lld --> threat --> plan --> build
  build <--> test
  build <--> review
  test --> docs --> deploy --> archive
```

| Stage | Owner | Output |
|---|---|---|
| Scope / requirements | `product-analyst` | `proposal.md`, spec deltas in `specs/<capability>/spec.md` |
| HLD | `solution-architect` | `design.md` (HLD part), ADRs in `docs/adr/` |
| LLD | `technical-designer` | `design.md` (LLD part), contracts in `contracts/` |
| Threat model | `security-reviewer` | `factory/threat-model.md` |
| Plan | `delivery-planner` | `tasks.md` (ordered, owner-tagged, verifiable) |
| Build | `backend-developer`, `frontend-developer`, `agent-developer`, `devops-engineer` | code in `services/`, `apps/`, `agents/`, `infra/` |
| Test | `test-engineer` | tests + `factory/test-report.md` (traceability matrix) |
| Review | `code-reviewer`, `security-reviewer` | `factory/review-code.md`, `factory/review-security.md` |
| Docs | `tech-writer` | READMEs, `docs/**`, `docs/demo/*`, CHANGELOG |
| Deploy | `devops-engineer` | dev deploy + smoke tests, `factory/deploy-report.md` |
| Archive | factory | change archived; main specs updated |

Build⇄test is capped at **3 cycles** and build⇄review at **2 cycles** per
change; beyond that the factory escalates to the human.

---

## Agent roster

| Agent | Persona | Stage | Writes |
|---|---|---|---|
| `factory` (primary) | Delivery director / orchestrator | All | `openspec/changes/<id>/factory/log.md`, roadmap status |
| `product-analyst` | Product owner / business analyst | Scope, Requirements | `docs/roadmap/*`, `proposal.md`, `specs/**` |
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

Agents use whatever model the human selects in opencode — agent files never pin
a model. Each agent's write scope is enforced by opencode permissions: agents
never edit outside their scope.

---

## Handoff protocol

The factory hands work to a subagent with a **FACTORY HANDOFF** message (change
id, stage, goal, inputs, exit criteria). Every subagent **must end its final
message** with exactly one fenced block:

```handoff
status: PASS | CHANGES_REQUESTED | FAIL | BLOCKED
change: <change-id>
stage: <scope|requirements|hld|lld|threat-model|plan|build|test|review-code|review-security|docs|deploy>
agent: <agent-id>
summary: <2-4 sentences>
artifacts:
  - <path>
issues:            # empty list when none
  - id: <stage>-<n>
    severity: blocker | major | minor
    owner: <agent-id that must act>
    detail: <what is wrong and where>
questions:         # only with BLOCKED: what the human must decide
  - <question>
next: <recommended next agent-id or "factory">
```

Status meanings:

- **PASS** — exit criteria met.
- **CHANGES_REQUESTED** — another agent must fix the listed issues.
- **FAIL** — this stage could not meet its criteria.
- **BLOCKED** — a human decision is needed.

Rules:

- Subagents never ask the human directly; they return `BLOCKED` with questions
  and the factory asks.
- The handoff block is the **verdict channel**. The dialogue record lives on
  the collaboration board (below).
- A handoff is **not accepted** while a board thread addressed to that agent is
  unanswered — the factory checks `threads --open --to <agent>` before
  accepting every handoff.

---

## Collaboration board

Agents collaborate through a persistent, threadable message board — the
dialogue record that complements the handoff block.

- **Storage:** `.opencode/board/messages/` — one JSON file per message
  (`m-NNNN.json`), committed with each stage's artifacts.
- **CLI:** `node scripts/factory-board.mjs` (aliased as `npm run board`).
- **Live UI:** `npm run board:ui` → **http://localhost:4711** — two tabs,
  auto-refreshing while agents post:
  - **Threads** — a Slack-style view of the board: thread sidebar (open
    threads flagged), message pane, and a reply box for the human.
  - **Kanban** — a pipeline view of every OpenSpec change, aggregated from
    all worktrees' factory logs, roadmaps and board messages: Done /
    Ready to archive / In progress / Blocked / Queued columns. Cards are
    tagged with the agent that last acted and the worktree; clicking a card
    expands its full stage history. Archived changes show a green
    "archived" badge.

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
node scripts/factory-board.mjs post   --author <agent> --kind <kind> --subject <s> \
    [--body <b> | --body-file <f>] [--thread <id>] [--refs <a,b>] [--to <agent[,agent]>]
node scripts/factory-board.mjs reply  --id <root-id> --author <agent> [--kind <kind>] [--body <b>]
node scripts/factory-board.mjs list   [--kind <kind>] [--thread <id>] [--open] [--limit <n>] [--json]
node scripts/factory-board.mjs threads [--open] [--to <agent>] [--json]
node scripts/factory-board.mjs show   <id> [--json]
node scripts/factory-board.mjs resolve <id> [--by <agent>]
```

`--to <agent>` (or a subject prefixed `@<agent>:`) addresses a message to a
specific agent.

### Obligations

- **Before starting a stage**, read open threads relevant to your inputs
  (`threads --open`); an unanswered challenge or red flag on your inputs is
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
- **Reviewers** post one message per finding addressed to the owner and verify
  the fix in-thread before PASS. **Developers and test-engineer** post a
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
`docs/roadmap/<initiative>.md` and delivered one change at a time in dependency
order. `openspec/specs/` holds delivered capability specs plus planned-baseline
specs for components not yet built; only archiving updates the main specs.

---

## Human approval points

The factory is automatic by default, but these always involve the human:

- **Permission prompts** for `cdk deploy` / `cdk destroy`, mutating `aws` CLI
  commands, `git push` and paths outside the repo (enforced in
  `opencode.jsonc`).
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
