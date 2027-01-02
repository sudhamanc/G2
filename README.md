# Galaxy 2.0

**Galaxy 2.0 is a TMF-standards order management system (OMS) for a Cable/Telco
company's complex managed enterprise orders** — long-running (weeks to months,
sometimes open for more than 12 months), multi-site, amended and cancelled
mid-flight, and fulfilled across several external systems Galaxy does not own.
It is a single pane of glass across order capture, catalog-driven orchestration,
fulfillment, billing and source-of-truth updates.

It is an **art-of-the-possible showcase**, not a production system: close to
fully built (real UIs, real workflows, real APIs, real AI agents), deployed on
AWS as **fully serverless** infrastructure, and built end-to-end by the
**opencode software factory** in this repo (see
[`docs/factory.md`](docs/factory.md)).

**No external system is wired for real.** Realistic simulators stand in for
CPQ, Cosmos, OSO, NRM and the inventories — each exposing its own vendor-style
OpenAPI with configurable latency, failure rates, callback delays and scripted
scenarios. The platform can **onboard a live system during a demo through
configuration alone**: register its endpoint in the integration hub, upload its
OpenAPI, let an agent propose mappings, test the call — no code deploy (the
full story is in
[Configure workflows and integrations without code](#configure-workflows-and-integrations-without-code)).

> Read [`AGENTS.md`](AGENTS.md) first: it is the single source of truth for the
> architecture (§2), the OpenSpec workflow (§3), the software factory (§4), the
> tech stack (§5) and the engineering standards (§8).

---

## Configure workflows and integrations without code

Galaxy's core design bet: **changing what the business does is configuration,
not code.** New products, revised fulfillment workflows and newly onboarded
external systems are all **data** — catalog entries, fulfillment patterns,
registry entries and mappings — edited through APIs at runtime. The one
exception: a genuinely **new connector or system type** needs a new transport
plug-in, which is code.

| To do this… | You change… | You do NOT touch… |
|---|---|---|
| Sell a new product | Catalog data: product spec + decomposition rule + a fulfillment pattern | Service code |
| Change how a service is fulfilled | A new version of its fulfillment pattern (draft → test → published) | Deployed code |
| Onboard a live fulfillment/billing system | Registry entry + mappings (endpoint, auth, secret reference, policies) | Code or deploy |
| Switch a simulator to the real system | The registry entry's endpoint URL | Code or deploy |
| Add a brand-new system *type* | A new connector transport (plug-in) | — this one is code |

### New products and workflows are catalog data

- **Decomposition rules** map a product spec and its characteristics to the
  CFS/RFS service specs needed to fulfill it — versioned, one active version
  per product spec, deterministic (same input, same result).
- **Fulfillment patterns** are versioned, data-defined workflow templates
  attached to a service spec: a dependency graph of steps — call system, wait
  for event, per-site fan-out, manual task, approval, timer, compensation —
  where every step carries a retry policy, a timeout and a point-of-no-return
  (PONR) flag.
- Patterns move **draft → test → published**, and a version can only be
  published after a **dry run** previews its plan (fan-out expanded per site,
  PONR markers, jeopardy timers) with no side effects. Published versions are
  immutable, and in-flight plans keep running on the version they were built
  from.
- At runtime, decomposition + patterns expand into the **orchestration plan**
  (plan items + dependency graph) that the plan coordinator executes — one
  durable execution per plan item. **Changing a workflow means publishing a new
  pattern version, not redeploying code.** Amendments and cancellations work
  the same way at runtime: the coordinator diffs revisions against the plan —
  items before PONR get a control callback (cancel or amend in place), items
  past PONR get follow-on items, or the amendment is rejected with a report.

### Onboard a live system with no deploy

```mermaid
flowchart LR
  REG["Register system<br/>(endpoint, auth, secret ref,<br/>timeouts, retry, rate limit, health check)"]
  OPENAPI["Upload its<br/>OpenAPI"]
  MAP["Agent proposes<br/>JSONata mappings<br/>(human activates)"]
  TEST["Test call"]
  BIND["Bind to a<br/>pattern step"]
  RUN["Run an order"]
  REG --> OPENAPI --> MAP --> TEST --> BIND --> RUN
```

Every step is configuration through the integration hub API. Switching a
registry entry from a simulator URL to the live URL is an endpoint update —
**no code deploy** — and every registry change is versioned and audited.
Outbound calls stay behind the SSRF guard (https only, registered hosts only).
Agent-proposed mappings are stored as `proposed` and only used after a human
activates them.

### What's delivered vs planned

The configure-without-code machinery is **delivered**: catalogs, decomposition
rules, fulfillment patterns with dry-run, the hub's registry, connectors and
mappings, capability routing, and the orchestration runtime that consumes the
patterns (see [What's delivered today](#whats-delivered-today)). Galaxy Studio's
visual pattern designer and onboarding wizard and the agents that propose
mappings are **planned** per the [full-platform roadmap](docs/roadmap/full-platform.md).

---

## Architecture at a glance

Two views of the same system: **what it does** (functional) and **what it runs
on** (technical). In both, solid boxes are built and running in dev, and dashed
boxes are planned ([full platform](docs/roadmap/full-platform.md)). Every external system is a
simulator today.

### Functional view

What comes in, what Galaxy does with it, and what goes out.

```mermaid
flowchart TB
  subgraph people["People"]
    direction LR
    PM["Customer project managers"]
    OPS["Order operations and admins"]
    DES["Catalog managers, service designers,<br/>integration engineers"]
  end

  subgraph channels["Experiences"]
    direction LR
    PORTAL["<b>Project Portal</b><br/>projects, sites, milestones, tasks,<br/>documents, status reports, work queue"]
    STUDIO["<b>Galaxy Studio</b><br/>orders, umbrella orders, fallout, reference data,<br/>users, roles, models, audit"]
    STUDIO2["<b>Studio designers</b><br/>catalog, workflow patterns,<br/>integration onboarding"]
  end

  subgraph ai["AI agents"]
    direction LR
    COPILOT["<b>galaxy-copilot</b><br/>routes each request to an agent"]
    AGENTS["<b>Component agents</b><br/>catalog design, order intake, fallout,<br/>integration onboarding, project status"]
  end

  CPQ["<b>CPQ</b><br/>quotes and sales catalog"]

  subgraph galaxy["Galaxy order management"]
    direction TB
    subgraph define["Define what can be ordered"]
      direction LR
      PC["<b>Product catalog</b><br/>products, versions, lifecycle<br/>TMF620"]
      SC["<b>Service catalog</b><br/>services, decomposition rules,<br/>fulfillment patterns<br/>TMF633"]
    end
    subgraph order["Capture and fulfill orders"]
      direction LR
      PO["<b>Product ordering</b><br/>validate, revise, cancel<br/>TMF622, TMF679"]
      SO["<b>Service ordering</b><br/>decompose into services<br/>TMF641"]
      ORCH["<b>Orchestration</b><br/>plan, run steps, jeopardy,<br/>fallout, compensation<br/>TMF701"]
    end
    subgraph after["Track, bill and update records"]
      direction LR
      PROJ["<b>Project management</b><br/>projects, sites, milestones, RAID,<br/>appointments, reports<br/>TMF701, TMF697, TMF646"]
      BB["<b>Billing bridge</b><br/>activate, start and stop charges<br/>TMF666, TMF678"]
      IS["<b>Inventory sync</b><br/>product, service, resource<br/>TMF637, TMF638, TMF639"]
      PA["<b>Party and account</b><br/>customers, billing accounts<br/>TMF629, TMF632, TMF666"]
      NOTIF["<b>Notifications</b><br/>in-app and email"]
    end
    subgraph shared["Shared by every component"]
      direction LR
      EH["<b>Event hub</b><br/>publish, subscribe, redrive<br/>TMF688"]
      IAM["<b>Identity and access</b><br/>sign-in, roles, groups, assignments<br/>TMF672"]
      MR["<b>Model registry</b><br/>bring your own AI model"]
    end
    IH["<b>Integration hub</b><br/>system registry, routing, mappings, callbacks<br/>TMF640, TMF652"]
  end

  subgraph external["External systems"]
    direction LR
    COSMOS["<b>Cosmos</b><br/>OTT security, third party"]
    OSO["<b>OSO</b><br/>connectivity"]
    NRM["<b>NRM</b><br/>billing"]
    INV["<b>Inventories</b><br/>product, service, resource"]
    PARTY["<b>Customer master</b>"]
    MAIL["<b>Email provider</b>"]
  end

  PM --> PORTAL
  OPS --> STUDIO
  DES --> STUDIO2
  PORTAL --> PROJ
  STUDIO --> PO
  STUDIO --> ORCH
  STUDIO2 -.-> SC
  STUDIO2 -.-> IH
  channels -.-> COPILOT
  COPILOT -.-> AGENTS
  AGENTS -.->|approved API tools only| galaxy

  CPQ ==>|product orders| PO
  PC -->|published products| PO
  SC -->|rules and patterns| SO
  PO ==> SO
  SO ==> ORCH
  ORCH ==>|progress events| PROJ
  ORCH ==>|progress events| BB
  ORCH ==>|progress events| IS
  PROJ --> NOTIF
  ORCH ==>|work requests| IH
  BB --> IH
  IS --> IH
  IH <==>|requests, callbacks, polling| COSMOS
  IH <==>|requests, callbacks, polling| OSO
  IH <--> NRM
  IH <--> INV
  PA <--> PARTY
  NOTIF --> MAIL

  classDef person fill:#fff3e0,stroke:#ef6c00,color:#4e2600
  classDef built fill:#e3f2fd,stroke:#1565c0,color:#0d2b4d
  classDef ext fill:#f3e5f5,stroke:#7b1fa2,color:#2a0a33
  classDef planned fill:#eceff1,stroke:#607d8b,color:#263238,stroke-dasharray:5 5
  class PM,OPS,DES person
  class PORTAL,STUDIO,PC,SC,PO,SO,ORCH,PROJ,BB,IS,PA,NOTIF,EH,IAM,MR,IH built
  class CPQ,COSMOS,OSO,NRM,INV,PARTY,MAIL ext
  class STUDIO2,COPILOT,AGENTS planned
  classDef layer fill:#fafafa,stroke:#b0bec5,color:#263238
  class people,channels,ai,galaxy,define,order,after,shared,external layer
```

Thick arrows follow one order from CPQ to fulfillment. Components announce
changes through the event hub, and identity and access checks every request;
those lines are left out to keep the picture readable.

### Technical view

The same system as AWS services and frameworks. Everything is serverless and in
`us-east-2`, except the web firewall, which CloudFront requires in `us-east-1`.

```mermaid
flowchart TB
  subgraph clients["Web apps in the browser"]
    direction LR
    STUDIO["<b>Galaxy Studio</b><br/>React 19, TypeScript, Vite,<br/>TanStack, Tailwind"]
    PORTAL["<b>Project Portal</b><br/>React 19, TypeScript, Vite,<br/>TanStack, Tailwind"]
  end

  CPQ["<b>CPQ</b><br/>order source"]

  subgraph edge["Web edge"]
    direction LR
    CF["<b>CloudFront + AWS WAF</b><br/>one address per app, forwards API calls"]
    SITE[("<b>S3</b><br/>web app files")]
    APPSYNC["<b>AppSync Events</b><br/>live screen updates"]
  end

  subgraph access["Identity"]
    direction LR
    COG["<b>Cognito</b><br/>PKCE for people,<br/>client credentials for systems"]
    AVP["<b>Verified Permissions</b><br/>Cedar policies"]
  end

  subgraph api["API layer"]
    APIGW["<b>API Gateway HTTP APIs</b><br/>one per component, contract-first OpenAPI 3.1, TMF630 style"]
  end

  subgraph compute["Compute: AWS Lambda, Python 3.13, Pydantic v2, Powertools"]
    direction LR
    FN["<b>Component functions</b><br/>catalogs, ordering, projects, party,<br/>billing, inventory, models, notifications"]
    COORD["<b>Plan coordinator</b><br/>starts the next eligible steps"]
    DUR["<b>Lambda Durable Functions</b><br/>one execution per plan item,<br/>waits weeks for callbacks"]
    HUB["<b>Integration hub functions</b><br/>REST and queue connectors, polling,<br/>signed callbacks, JSONata mappings"]
  end

  subgraph messaging["Messaging: CloudEvents 1.0, AsyncAPI 3.0"]
    direction LR
    BUS["<b>EventBridge</b><br/>custom event bus"]
    SQS["<b>SQS</b><br/>queue and dead-letter queue<br/>per consumer"]
    SCHED["<b>EventBridge Scheduler</b><br/>timers and sweepers"]
  end

  subgraph data["Data"]
    direction LR
    DSQL[("<b>Aurora DSQL</b><br/>catalogs, orders, plans, projects,<br/>outbox; separate cluster<br/>for notifications")]
    DDB[("<b>DynamoDB</b><br/>idempotency, callback matching,<br/>rate limits, simulator state")]
    S3[("<b>S3</b><br/>project documents,<br/>uploaded OpenAPI files")]
    SM["<b>Secrets Manager</b><br/>all credentials and model keys"]
  end

  subgraph agents["AI agents"]
    direction LR
    RUNTIME["<b>Bedrock AgentCore Runtime</b><br/>Google ADK, Python;<br/>a sample agent today"]
    GW["<b>AgentCore Gateway</b><br/>component APIs as MCP tools"]
    LLM["<b>LiteLLM</b><br/>model chosen in the model registry"]
    PROVIDER["<b>Any model provider</b>"]
  end

  subgraph external["External systems"]
    direction LR
    EXT1["<b>Fulfillment</b><br/>Cosmos, OSO"]
    EXT2["<b>Billing</b><br/>NRM"]
    EXT3["<b>Records</b><br/>inventories, customer master"]
    EXT4["<b>Email</b>"]
  end

  subgraph operate["Build and operate"]
    direction LR
    CDK["<b>AWS CDK</b><br/>TypeScript, cdk-nag"]
    OBS["<b>CloudWatch + X-Ray</b><br/>logs, metrics, traces"]
    LF["<b>Langfuse</b><br/>agent traces"]
  end

  BUS --> SQS
  COORD -->|start, signal| DUR
  DUR -->|call system| HUB
  RUNTIME --> GW
  RUNTIME --> LLM
  LLM --> PROVIDER

  clients -->|"pages, API calls and live updates"| edge
  clients -->|sign in| access
  edge -->|API calls with a JWT| api
  CPQ -->|product orders| api
  agents -->|approved tools only| api
  api --> compute
  compute -->|check every request| access
  compute <-->|"publish and consume events"| messaging
  compute -->|"read and write"| data
  compute <-->|"REST, queues, signed callbacks"| external

  classDef client fill:#fff3e0,stroke:#ef6c00,color:#4e2600
  classDef aws fill:#e3f2fd,stroke:#1565c0,color:#0d2b4d
  classDef store fill:#e8f5e9,stroke:#2e7d32,color:#1b3d1e
  classDef ext fill:#f3e5f5,stroke:#7b1fa2,color:#2a0a33
  classDef planned fill:#eceff1,stroke:#607d8b,color:#263238,stroke-dasharray:5 5
  class STUDIO,PORTAL client
  class CPQ,EXT1,EXT2,EXT3,EXT4,PROVIDER ext
  class CF,APPSYNC,COG,AVP,APIGW,FN,COORD,DUR,HUB,BUS,SQS,SCHED,CDK,OBS,LF,RUNTIME,GW,LLM aws
  class SITE,DSQL,DDB,S3,SM store
  classDef layer fill:#fafafa,stroke:#b0bec5,color:#263238
  class clients,edge,access,api,compute,messaging,data,agents,external,operate layer
```

The full list of tools and versions is in [Tech stack](#tech-stack). CPQ can
also place orders straight onto an SQS queue. Data models and request flows are in the
[architecture brief](docs/architecture/architecture-brief.md).

### Catalog-driven orchestration — the heart of the system

1. A product order arrives (TMF622) and is validated against the **published
   catalog version** it references.
2. **Decomposition rules** turn order items into service order items (TMF641).
   Each service spec's **fulfillment pattern** — a versioned, data-defined
   workflow template (call system, wait for event, per-site fan-out, manual
   task, approval, timer, compensation) — expands into **plan items** with
   dependencies. The resulting **orchestration plan** is stored in Aurora DSQL.
3. **Each plan item runs as its own AWS Lambda Durable Functions execution**
   (weeks long, never years). It calls the target system through the
   integration hub, waits for a callback, falls back to polling when a callback
   is late, raises jeopardy on timers, and compensates (saga) on failure before
   the point of no return (PONR).
4. The **plan coordinator** is a plain, event-driven Lambda. When an item
   completes or fails it updates the plan (OCC-safe) and starts newly eligible
   items. **No execution lives at order level, so orders can stay open longer
   than 12 months.**
5. **Guardrail:** a plan item whose wait approaches the 1-year durable limit
   persists its state and restarts as a fresh execution (manual
   continue-as-new).
6. **Amendments and cancellations:** the coordinator diffs revisions against
   the plan. Items before PONR get a control callback (cancel or amend); items
   past PONR get follow-on items, or the amendment is rejected.
7. **Status for UIs comes from event-fed projections**, never from querying
   executions.
8. **New products need catalog data and patterns, not code** — unless a new
   system type needs a new connector (see
   [Configure workflows and integrations without code](#configure-workflows-and-integrations-without-code)).

### Integration framework — live onboarding

The hub's mechanics; the end-to-end no-deploy story is in
[Configure workflows and integrations without code](#configure-workflows-and-integrations-without-code).

- **System registry:** endpoint, auth type (API key, OAuth2 client
  credentials, basic), secret reference, timeouts, retry policy, rate limit and
  health check per system.
- **Generic connectors (transports):** REST sync, REST + webhook callback,
  SQS/EventBridge async, and polling. New transports are plug-ins.
- **Mappings:** JSONata templates between TMF models and system payloads,
  edited in Studio; agents can propose mappings from an uploaded OpenAPI spec.
- **Demo path:** register a system → upload its OpenAPI → agent proposes
  mappings → test call → bind to a pattern step → run an order. Switching a
  registry entry from simulator to a live URL works with **no deploy**.
- **SSRF guard:** outbound calls only to registered, validated hosts; private,
  link-local and metadata IP ranges are blocked.

### Events and messaging

- An **EventBridge custom bus** acts as the **TMF688 event hub**. Each consumer
  gets its own **SQS queue + DLQ** (`maxReceiveCount` 5).
- **CloudEvents 1.0** envelopes: `type` = `galaxy.<component>.<TmfEventType>`,
  `source` = component, `subject` = resource id, `data` = the TMF event
  payload, with `correlationid` and `orderid` extensions.
- **Transactional outbox:** the event row is written in the same DSQL
  transaction as the state change, published right after commit, and a
  scheduled sweeper republishes anything left unpublished.
- **Consumers are idempotent** (dedup on event id). **Retry ownership is
  layered:** durable step retries for external calls, SQS redrive for event
  delivery, fallout tasks when retries are exhausted — never two at once.

### AI agents and bring-your-own-model

- **Google ADK (Python)** on **Amazon Bedrock AgentCore Runtime**; one agent
  per component plus a **`galaxy-copilot` supervisor** that routes over A2A.
- Each component's OpenAPI spec is exposed as **MCP tools through AgentCore
  Gateway** — agents act only through those tools, never through direct
  database access.
- Agents reference a **model profile name** (`reasoning`, `fast`, …), never a
  provider or model ID. Profiles live in **`model-registry`** (provider, base
  URL, model ID, auth type, secret ARN, timeouts, fallback) and are resolved at
  runtime through ADK's LiteLLM wrapper. **API keys live only in AWS Secrets
  Manager.** An admin can swap the model behind an agent with no deploy.
- Tool output and documents are treated as untrusted input (prompt-injection
  safe); side-effecting tools require the permission model in `identity-access`.

---

## Tech stack

| Layer | Choice |
|---|---|
| Languages | Python 3.13 (services, workflows, connectors, simulators, agents); TypeScript (UIs, CDK) |
| Python tooling | uv workspace, ruff, mypy --strict, pytest (+ pytest-cov, hypothesis, moto), Pydantic v2, AWS Lambda Powertools |
| TS tooling | npm workspaces, React 19, Vite, TanStack Router + Query, shadcn/ui, AG Grid, React Flow, Monaco, RJSF, Vitest, Playwright, tsc --strict |
| APIs | Amazon API Gateway HTTP API + Lambda, Cognito JWT authorizer. Contract-first OpenAPI 3.1 in `contracts/openapi/`, linted with Redocly CLI |
| Orchestration | AWS Lambda Durable Functions (Python SDK), one execution per plan item, plus an event-driven plan coordinator |
| Events | EventBridge custom bus, SQS (+ DLQ), EventBridge Scheduler. AsyncAPI 3.0 in `contracts/asyncapi/` |
| Data | Aurora DSQL (domain data), DynamoDB (idempotency, callback correlation, TTL key-value), S3 (documents, event archive) |
| Caching | In-memory per execution environment for immutable versioned catalog data, Parameters & Secrets Lambda Extension, CloudFront, HTTP ETags. No ElastiCache |
| Agents | Google ADK (Python) on Bedrock AgentCore Runtime; MCP through AgentCore Gateway; models via LiteLLM with BYO model profiles |
| Live UI updates | AWS AppSync Events |
| Auth | Amazon Cognito (user pool + M2M client credentials), Amazon Verified Permissions (Cedar) |
| Frontend hosting | S3 + CloudFront + AWS WAF |
| IaC | AWS CDK (TypeScript) with cdk-nag |
| Observability | CloudWatch Logs and metrics, X-Ray, Powertools structured logs, durable execution history, correlation ids end to end |

---

## Modules

Each component is a deployable unit with a **REST API (OpenAPI) + events + MCP
tools + an ADK agent**.

| Component (folder) | Responsibility | TMF APIs |
|---|---|---|
| `product-catalog` | Product specs, characteristics, versions, lifecycle (draft → test → active → retired) | TMF620 |
| `service-catalog` | CFS/RFS specs, decomposition rules, fulfillment patterns | TMF633 |
| `product-ordering` | Accept orders from CPQ (sync REST + async queue), validate, revisions, cancellation | TMF622, TMF679 |
| `service-ordering` | Decompose product orders into service orders | TMF641 |
| `orchestration` | Build the plan, plan coordinator, plan-item durable executions, jeopardy, fallout | TMF701 |
| `integration-hub` | System registry, connectors, callback receivers, mappings, onboarding wizard backend | TMF652 / TMF640 |
| `inventory-sync` | Update product/service/resource inventory sources of truth, local projection | TMF637/638/639 |
| `party-account` | Customer, party, billing-account references | TMF629, TMF632, TMF666 |
| `billing-bridge` | NRM integration: billing account, product activation, charge start/stop | TMF666 / TMF678 |
| `project-management` | Customer projects, sites, milestones, RAID, tasks, appointments, status reports | TMF701, TMF697, TMF646 |
| `notifications` | Templated email notifications from platform events, with an email-capture simulator in dev | internal |
| `event-hub` | TMF688 hub/listener registration, event bus, outbox sweeper, DLQ redrive | TMF688 |
| `model-registry` | Bring-your-own-model profiles, secret references, agent-to-profile bindings | internal |
| `identity-access` | Cognito, roles, Verified Permissions (Cedar), PM-to-customer assignment | TMF672 |
| `apps/project-portal` | UI for customer project managers | — |
| `apps/studio` | UI for catalog, workflows, integrations, operations, admin | — |
| `agents/*` | ADK agents, one per component, plus the `galaxy-copilot` supervisor | — |
| `simulators/*` | CPQ, Cosmos, OSO, NRM, inventory and party simulators | — |

Shared code lives in `packages/py-common` (`galaxy_common`: Powertools setup,
TMF base models, DSQL access with OCC retry, transactional outbox,
idempotency, error model, correlation ids) and, for the UIs,
`packages/ui-kit` + `packages/api-clients` (generated from contracts).

---

## AWS components and deployment (IaC)

Everything is **AWS-only, fully serverless, region `us-east-2`**, scale-to-zero
wherever possible. No VPC, no NAT gateways, no always-on compute.

| Concern | AWS service |
|---|---|
| Compute | Lambda (incl. **Durable Functions** for plan items), custom-resource Lambdas |
| APIs | API Gateway HTTP API + Cognito JWT authorizer |
| Data | **Aurora DSQL** (domain data, OCC transactions), **DynamoDB** (idempotency, callback correlation), **S3** (documents, event archive) |
| Events | EventBridge custom bus + Scheduler, SQS + DLQ per consumer |
| Auth | Cognito (PKCE users + M2M client credentials), Verified Permissions (Cedar) |
| Agents | Bedrock AgentCore Runtime + AgentCore Gateway (MCP) |
| Secrets | Secrets Manager only — never in code, repo, database, logs or step results |
| UI hosting | S3 + CloudFront + AWS WAF; AppSync Events for live updates |
| Observability | CloudWatch Logs/metrics, X-Ray |

**IaC is AWS CDK (TypeScript)** in [`infra/`](infra/) — one stack per component
group, `cdk-nag` clean, with custom aspects enforcing region confinement and
required tags (`project=galaxy`, `env`, `component`). Deployed stacks follow
`Galaxy-dev-<Name>`: Baseline, Foundation (DSQL + idempotency), Identity,
ComponentIdentities, EventHub, ProductCatalog, ServiceCatalog, CpqSimulator,
ProductOrdering, ServiceOrdering, PartySimulator, PartyAccount, ModelRegistry,
IntegrationHub, InventorySync, HubSeed, BillingBridge, Orchestration,
ProjectManagement, Notifications, InventorySimulator, NrmSimulator,
CosmosSimulator, OsoSimulator, EmailCaptureSimulator and two test stubs. See [`infra/README.md`](infra/README.md) and the
[deploy runbook](docs/runbooks/deploy-dev.md).

**Contract-first:** OpenAPI 3.1 (`contracts/openapi/`) and AsyncAPI 3.0
(`contracts/asyncapi/`) are the source of truth; models and clients are
generated from them; Schemathesis runs contract conformance tests against the
specs. Hand-written models that drift from contracts are defects.

---

## Observability and logging

- **Structured JSON logs** via AWS Lambda Powertools, with `correlation_id` on
  every line; **`X-Correlation-Id` and `traceparent` propagate end to end**
  through HTTP, events, durable executions and agent tool calls.
- **CloudWatch Logs + metrics + X-Ray** tracing on every Lambda; durable
  execution history for plan-item workflows.
- **Event archive in S3**; DLQ depth and redrive visible in the operations UI.
- **Langfuse** traces every agent run through one shared foundation,
  [`packages/agent-tracing`](packages/agent-tracing/README.md), and the
  factory's own agents through a local OpenCode plugin (ADR-0016, ADR-0017).
  Product agents start using it when they are built.

---

## TMF standards

Galaxy follows **TM Forum Open APIs (v5 shapes where published, else v4)** and
the **TMF630 REST conventions** on every API, including internal ones:

- resources carry `id`, `href`, `@type`, `@baseType`, `@schemaLocation`;
- collections support `offset`/`limit` with `X-Total-Count` / `X-Result-Count`
  headers and `fields=` attribute selection;
- updates use `PATCH` with `application/merge-patch+json`;
- errors use the TMF `Error` schema;
- events use **hub/listener registration (TMF688)**.

APIs in use or planned per component: **TMF620** (product catalog), **TMF622 /
TMF679** (product ordering), **TMF633** (service catalog), **TMF641** (service
ordering), **TMF629 / TMF632 / TMF666** (party & account), **TMF637/638/639**
(inventory), **TMF666 / TMF678** (billing), **TMF688** (event hub), **TMF701**
(procedures / project management), **TMF697 / TMF646** (appointments,
workflow), **TMF672** (identity), **TMF652 / TMF640** (integration hub).

---

## User interfaces

Two React SPAs, extended one factory run at a time. Today the Project Portal has
projects, documents and notes, the release hierarchy, and live order and site
status. Galaxy Studio has reference data, orders with the live plan graph, the
fallout queue and the umbrella-order cockpit. Both are hosted
in dev at public addresses with sign-in. The full
target scope:

- **Project Portal** — for customer project managers: portfolio health (RAG)
  and project Gantt; a site × service status matrix and live per-site
  timelines; jeopardy and RAID, tasks and appointments, documents; exportable
  status reports; and a project-status agent chat. A PM sees **only their
  assigned customers** (Cedar policy).
- **Galaxy Studio** — for internal roles: product and service catalog
  designers with a **visual fulfillment-pattern designer** (graph), dry-run and
  promotion; the integration registry and onboarding wizard; the order
  operations cockpit (live plan graph, fallout queue, DLQ redrive, audit); and
  admin screens for users, roles, PM-to-customer assignments and the model
  registry.

Live updates use **AppSync Events**; login uses **Cognito (PKCE)**;
authorization uses **Verified Permissions**.

---

## Simulators

Every external system has a vendor-like simulator with its own OpenAPI
contract, an admin-protected control API (config, scenarios, seed, reset) and
scripted deterministic scenarios:

| Simulator | Stands in for | State |
|---|---|---|
| [`simulators/cpq`](simulators/cpq/README.md) | CPQ — submits TMF622 product orders with idempotency keys, scripted latency/failure | **Delivered** |
| [`simulators/party`](simulators/party/README.md) | Customer/party source of truth | **Delivered** |
| [`simulators/inventory`](simulators/inventory/README.md) | Product/service/resource inventories | **Delivered** |
| [`simulators/nrm`](simulators/nrm/README.md) | NRM billing (charge start/stop, confirmations) | **Delivered** |
| [`simulators/cosmos`](simulators/cosmos/README.md) | Cosmos — OTT security and third-party fulfillment | **Delivered** |
| [`simulators/oso`](simulators/oso/README.md) | OSO — connectivity fulfillment | **Delivered** |
| [`simulators/email-capture`](simulators/email-capture/README.md) | Outbound email provider | **Delivered** |

---

## What's delivered today

Status as of 2026-12-28, from the [roadmaps](docs/roadmap/),
[CHANGELOG.md](CHANGELOG.md) and factory logs. Components not yet built carry
**planned-baseline specs** in [`openspec/specs/`](openspec/specs/).

| Area | State |
|---|---|
| Platform baseline, `galaxy_common`, identity & access, event hub | **Deployed, archived** |
| Product catalog and service catalog, with effective dates, environments and approved promotion | **Deployed, archived** |
| Reference data management in both catalogs | **Deployed, archived.** One e2e task was waived |
| Product ordering, with intake routing, agreements and retired-version rules | **Deployed, archived** |
| Service ordering, orchestration, integration hub, inventory sync (with installed-base read and adopt) | **Deployed, archived** |
| Party & account, billing bridge, model registry, notifications | **Deployed, archived** |
| Project management: core, reporting and appointments, documents and notes, audit trail | **Deployed, archived** |
| CPQ, Cosmos, OSO, NRM, inventory, party and email-capture simulators | **Deployed, archived** |
| Langfuse agent tracing and the factory command center | **Delivered, archived** |
| Appointment flowback, project hierarchy, four-date model, archetype registry, shared outbox publisher | **Deployed, archived** |
| Capability registry and routing | **Deployed, archived.** Routing a real order by capability is checked in `wire-walking-skeleton-demo` |
| Order operations, umbrella cockpit and project status screens (Studio and Portal) | **Deployed.** Open [Studio](https://d3ilccxboutahx.cloudfront.net) or the [Project Portal](https://d1c89ifg7dyng9.cloudfront.net) and sign in with a Galaxy account |
| PM assignment queue, handoff and closure checklists | **Deployed, archived** |
| Order reads limited to a project manager's assigned customers | **Deployed, archived** |
| Agent runtime and AgentCore Gateway, with a sample agent | **Deployed, archived.** The live end-to-end agent checks are still to be run |
| Component agents and the copilot, the rest of Studio and Portal, bulk operations and the other stakeholder gaps | **Planned** ([full platform](docs/roadmap/full-platform.md), [stakeholder gaps](docs/roadmap/consolidate-requirements-and-close-stakeholder-gaps.md)) |

---

## Repository layout

```text
apps/
  project-portal/          React SPA for customer project managers
  studio/                  React SPA for catalog, workflows, integrations, ops, admin
packages/
  ui-kit/                  shared design system (TS)
  api-clients/             TS clients generated from contracts/
  py-common/               galaxy_common shared library
  fulfillment-dsl/         fulfillment-pattern DSL
  fulfillment-core/        shared fulfillment-simulator core
  agent-tracing/           Langfuse tracing foundation for agents
services/<component>/      one folder per component (Python Lambdas): src/, tests/, README.md
agents/<agent>/            ADK agents (src/, evals/, README.md)
simulators/<system>/       cpq, cosmos, oso, nrm, inventories, party
contracts/
  openapi/                 OpenAPI 3.1 (TMF-conformant) per component and per simulator
  asyncapi/                AsyncAPI 3.0 event contracts
infra/                     AWS CDK app (TypeScript), one stack per component group
tests/
  e2e/  contract/  load/
docs/
  adr/  architecture/  roadmap/  runbooks/  demo/
openspec/                  specs + changes (OpenSpec)
.opencode/                 factory agents, commands, skills, collaboration board
```

---

## Running it

The repo is a two-language workspace: a [uv](https://docs.astral.sh/uv/)
workspace for Python (members discovered by glob — a new folder with a
`pyproject.toml` is picked up automatically) and npm workspaces for
TypeScript. Prerequisites: Node ≥ 22.20 and uv with Python 3.13.

```bash
npm install    # root + npm workspaces
uv sync        # Python workspace venv + dev tools
```

| Command | What it does |
|---|---|
| `npm run lint` | ruff + per-workspace TS lint |
| `npm run typecheck` | mypy --strict + per-workspace TS typecheck |
| `npm run test` | pytest + per-workspace TS tests |
| `npm run check` | the one-command repository gate (lint + typecheck + test) |
| `npm run infra:check` | `check` + `cdk synth` — region-confinement, required-tags and cdk-nag must report zero findings |
| `npm run smoke` | post-deploy smoke test against the health endpoint |
| `node scripts/factory-dashboard.mjs` | [Factory command center](docs/runbooks/factory-command-center.md) → http://localhost:4711 |

The factory releases to dev with `node scripts/release.mjs apply --target=dev`, which stops
before deleting or replacing anything live. Teardown needs a person. See
the [deploy runbook](docs/runbooks/deploy-dev.md).

---

## Built by the software factory

Galaxy uses the [shared Factory](https://github.com/sudhamanc/factory/tree/9b48189f1285d3f562b99a63e783f0340797a222). Use Node 24.5+ and run the following from the root of each trusted Galaxy checkout. Install the project dependencies using the setup steps above so `npx openspec` resolves Galaxy’s local pin.

```bash
npm ci --prefix .factory --ignore-scripts
node .factory/verify.mjs
node scripts/factory-dashboard.mjs
```

Open the dashboard at http://localhost:4711 and launch OpenCode from the same checkout. For existing sessions follow the [cutover steps](docs/factory.md#switch-an-existing-checkout) before dispatch. Preserve the existing tracing plugin and its separate dependency setup. Project overrides live in `.factory/roles/` and `.factory/config.json`. Regenerate with `node .factory/node_modules/software-factory/bin/software-factory.mjs sync` after edits.

Before resuming an active change, confirm the intended outcome in an independent project Markdown document. Follow the [validation and lessons workflow](docs/factory.md#independent-validation-and-lessons). Review project-local suggestions under **Insights → Lessons**.

Every major change in this repo — proposal, specs, validation, design, threat model, plan,
build, test, review, docs, deploy, archive — is driven by the **opencode
software factory**: a pipeline of specialist agents (product analyst, spec validator, solution
architect, technical designer, security reviewer, delivery planner, backend /
frontend / agent / devops developers, test engineer, code reviewer, technical
writer) that collaborate through a **handoff protocol** and a persistent
**collaboration board**, with the human handling escalations and teardown.

```
/factory <high-level requirement>     plan the work, then start the features
/factory-resume <change-id>           resume from the last recorded stage
/factory-status                       read-only status
```

Start with the `coordinator` agent, the default in OpenCode. It answers questions and plans
work on the model you choose there. Features run on the model saved in `.factory/config.json`.

Full details — the agent roster, pipeline stages, the handoff block, the
collaboration board (CLI + live UI) and the OpenSpec workflow — live in
**[`docs/factory.md`](docs/factory.md)**.

---

## Documentation map

| Path | Contents |
|---|---|
| [`AGENTS.md`](AGENTS.md) | Single source of truth: architecture (§2), OpenSpec (§3), factory (§4), tech stack (§5), standards (§8) |
| [`docs/factory.md`](docs/factory.md) | The software factory: agents, pipeline, handoffs, collaboration board |
| [`docs/architecture/architecture-brief.md`](docs/architecture/architecture-brief.md) | Detailed system brief: C4 diagrams, data model, flows |
| [`docs/roadmap/`](docs/roadmap/) | Initiative roadmaps: [platform foundations](docs/roadmap/platform-foundations.md), [order walking skeleton](docs/roadmap/order-walking-skeleton.md), [full platform](docs/roadmap/full-platform.md), [stakeholder gaps](docs/roadmap/consolidate-requirements-and-close-stakeholder-gaps.md), [factory tooling](docs/roadmap/factory-tooling.md) |
| [`docs/adr/`](docs/adr/) | Architecture decision records |
| [`docs/runbooks/`](docs/runbooks/) | Operational runbooks (e.g. [deploy-dev](docs/runbooks/deploy-dev.md)) |
| [`docs/demo/`](docs/demo/) | Demo scripts per change |
| [`openspec/`](openspec/) | Specs and changes (OpenSpec): `specs/` holds delivered and planned-baseline capability specs; `changes/` holds active and archived changes |
| [`CHANGELOG.md`](CHANGELOG.md) | One entry per change, newest first |
