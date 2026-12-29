# Galaxy 2.0 — Architecture Brief

A comprehensive architecture brief for the Galaxy 2.0 repository: a TMF-standards
order management system (OMS) for complex managed enterprise orders, built as an
art-of-the-possible showcase on AWS serverless infrastructure.

> **Delivery status as of 2026-12-28.** The platform foundation, every backend
> component in AGENTS.md §2.1, the shared notification service and all the
> simulators are built and run in the `us-east-2` dev environment. The Project
> Portal and Galaxy Studio have their first working screens, hosted on CloudFront.
> The ADK agents and AgentCore Gateway are planned. Diagrams mark planned
> elements explicitly. The [README](../../README.md#whats-delivered-today) holds
> the delivery table and the [changelog](../../CHANGELOG.md) the detail per change.

## Table of contents

- [Overview](#overview)
- [Problem Definitions & Business Context](#problem-definitions--business-context)
  - [Problem Statement](#problem-statement)
  - [Business Context](#business-context)
- [C4 System Context Diagram](#c4-system-context-diagram)
- [System Overview](#system-overview)
  - [C4 Container Diagram](#c4-container-diagram)
  - [C4 Container Diagram Explanation](#c4-container-diagram-explanation)
  - [Request Flow Sequence — identity & access](#request-flow-sequence--identity--access)
  - [Request Flow Sequence — order orchestration](#request-flow-sequence--order-orchestration)
  - [Technology Stack](#technology-stack)
- [Agent Observability (Langfuse)](#agent-observability-langfuse)
- [System Data Models](#system-data-models)
  - [Data Model ER Diagram — identity_* tables](#data-model-er-diagram--identity_tables)
  - [Data Model Explanation](#data-model-explanation)
- [API Endpoints](#api-endpoints)
  - [Public API Endpoints](#public-api-endpoints)
  - [Internal API Endpoints](#internal-api-endpoints)
  - [Component APIs](#component-apis)
- [Deployment Architecture](#deployment-architecture)
- [Document Metadata](#document-metadata)

---

## Overview

**Galaxy 2.0** is a TMF-standards order management system for a Cable/Telco
company's complex managed enterprise orders. It acts as a **single pane of
glass** across order capture, orchestration, fulfillment, billing and
source-of-truth updates. Orders are long-running (weeks to months, sometimes
open for more than 12 months), multi-site, frequently amended mid-flight, and
fulfilled across several external systems that Galaxy does not own.

The system is an **art-of-the-possible showcase**, not a production system:
it must be close to fully built — real UIs, real workflows, real APIs, real AI
agents — but it is never wired to real external systems. Realistic **simulators**
stand in for every external system (CPQ, Cosmos, OSO, NRM, inventories), and the
platform must be able to **onboard a live system during a demo** through
configuration alone, with no code deploy.

Three kinds of people use it:

| Persona | Application | Goal |
|---|---|---|
| **Customer project manager (CPM)** | Project Portal | Track customer projects, sites, milestones, jeopardy and RAID; produce status reports |
| **Internal staff** (catalog manager, service designer, integration engineer, order operations, platform admin) | Galaxy Studio | Define catalog and fulfillment patterns, onboard integrations, monitor and recover orders, administer users and roles |
| **Machine systems** | — | Submit orders (CPQ, TMF622) and consume status/events; M2M clients authenticate with client-credentials tokens |

The repository is built by an **opencode software factory** (a pipeline of
specialized AI agents) driven by **OpenSpec** spec-driven development — every
major change goes through `proposal.md → specs → design.md → tasks.md`, build,
test, review, docs, deploy and archive. `AGENTS.md` is the single source of
truth for architecture and engineering standards.

---

## Problem Definitions & Business Context

### Problem Statement

Enterprise telecom orders are hard to fulfill:

- **Complexity.** A single enterprise order bundles OTT security, connectivity
  (DIA, SD-WAN, broadband) and third-party products across many customer sites.
  Each site × product combination decomposes into service-level work that spans
  multiple fulfillment systems.
- **Fragmentation.** No single system holds the whole picture: CPQ owns the
  sales catalog and quotes, Cosmos fulfills OTT security and third-party
  products, OSO fulfills connectivity, NRM handles billing, and separate
  inventories are the sources of truth for party, product, service and resource
  data. Order status is scattered across all of them.
- **Duration and churn.** Orders stay open for weeks to months — and can remain
  open longer than 12 months, which breaks conventional workflow engines with
  hard execution-time limits. Orders are amended (revisions, supplements, MACD)
  and cancelled mid-flight, sometimes past the point of no return.
- **Failure is normal.** External systems time out, call back late, or fail
  outright. Without systematic jeopardy detection, fallout handling and
  compensation, a single stuck item stalls a whole multi-site rollout.

Galaxy 2.0 solves this with **catalog-driven orchestration**: product
specifications and decomposition rules (TMF620/TMF633) plus versioned,
data-defined **fulfillment patterns** generate a dependency graph of **plan
items**; each plan item runs as its own **Lambda Durable Functions execution**
(safe for weeks, with a 1-year rollover guard), coordinated by a plain
event-driven Lambda — so no execution lives at order level and orders can stay
open indefinitely. New products need catalog data and patterns, not code.

### Business Context

- **Primary Users:**
  - Customer project managers (external, per-customer scoping — a PM sees only
    their assigned customers' data).
  - Internal Galaxy staff: catalog managers, service designers, integration
    engineers, order operations, platform admins.
  - Machine clients: CPQ (order intake, TMF622), fulfillment and billing
    systems (callbacks), monitoring tooling.
- **Use Cases:**
  - Accept and validate product orders from CPQ (sync REST and async queue);
    decompose into service orders; build and run orchestration plans.
  - Track jeopardy and fallout; retry, skip, compensate; replay failed messages.
  - Report project status to customers (Gantt, site × service matrix, RAG,
    exportable status reports, project-status agent chat).
  - Onboard a new external system live during a demo: register → upload its
    OpenAPI → agent proposes mappings → test call → bind to a pattern step →
    run an order.
- **Non-functional requirements:**
  - **Cost:** AWS Free plan, scale-to-zero only; idle cost ≈ $0. Anything with
    an hourly charge needs an ADR and human approval. No VPC, NAT gateways,
    Amazon MQ, MSK, Kinesis, ElastiCache.
  - **Region:** every resource in `us-east-2` (exception: CloudFront-required
    resources in `us-east-1`). No cross-Region features.
  - **Scale (showcase):** demo-scale volumes; the architecture must nonetheless
    be the real thing — real APIs, real durable workflows, real events.
  - **Security:** every API authenticated (Cognito JWT / client credentials);
    authorization via Verified Permissions (Cedar), fail closed; secrets only in
    Secrets Manager; SSRF-guarded outbound integration calls; `cdk-nag` clean.
  - **Standards:** TMF Open APIs (v5 where published, else v4), TMF630 REST
    conventions, TMF688 events as CloudEvents 1.0 on an EventBridge custom bus.
- **Integration Points (all external systems are simulated, none built here):**
  - **CPQ** — sends product orders (TMF622); owns the sales catalog. Simulated.
  - **Cosmos** — in-house fulfillment for OTT security and third-party products. Simulated.
  - **OSO** — connectivity fulfillment. Simulated.
  - **NRM** (Netcracker Revenue Management) — billing. Simulated.
  - **Inventories** — party, product, service, resource sources of truth that
    Galaxy updates but does not own. Simulated.

---

## C4 System Context Diagram

The system in its environment. External systems are **simulated**. Every edge
below exists today.

```mermaid
graph TD
    subgraph Users ["👤 People and systems"]
        CPM["📊 Customer project manager<br/>Project Portal"]
        ADMIN["🛠️ Internal staff<br/>catalog, integrations, ops, admin"]
        M2M["🤖 Machine client<br/>client-credentials token"]
    end

    subgraph Galaxy ["📦 Galaxy 2.0 — TMF OMS showcase"]
        PORTAL["🖥️ Project Portal<br/>React SPA — partly built, not hosted"]
        STUDIO["🖥️ Galaxy Studio<br/>React SPA — partly built, not hosted"]
        APIS["🎯 Galaxy component APIs<br/>API Gateway HTTP API + Lambda"]
        AUTHZ["🔐 Identity and access<br/>Cognito + Verified Permissions"]
    end

    subgraph Ext ["🌐 External systems — simulated, never built"]
        CPQ(("🧾 CPQ<br/>sales catalog and quotes"))
        COSMOS(("📡 Cosmos<br/>OTT security fulfillment"))
        OSO(("🌐 OSO<br/>connectivity fulfillment"))
        NRM(("💳 NRM<br/>billing"))
        INV(("🗄️ Inventories<br/>party, product, service, resource"))
    end

    CPM -->|HTTPS + Cognito JWT PKCE| PORTAL
    ADMIN -->|HTTPS + Cognito JWT| STUDIO
    M2M -->|HTTPS client-credentials token| APIS
    PORTAL -->|HTTPS REST TMF622/641/701| APIS
    STUDIO -->|HTTPS REST + AppSync Events| APIS
    APIS --> AUTHZ
    CPQ -->|TMF622 order intake via integration hub| APIS
    APIS -->|TMF640/TMF652 connectors, callbacks, polling| COSMOS
    APIS -->|connectors| OSO
    APIS -->|TMF666/678 billing bridge| NRM
    APIS -->|TMF637/638/639 inventory updates| INV

    classDef user fill:#fff3e0,stroke:#ef6c00,color:#4e2600
    classDef system fill:#e1f5fe,stroke:#0277bd,color:#012a3a
    classDef external fill:#f3e5f5,stroke:#7b1fa2,color:#2a0a33
    class CPM,ADMIN,M2M user
    class PORTAL,STUDIO,APIS,AUTHZ system
    class CPQ,COSMOS,OSO,NRM,INV external
```

**Legend:** orange = people/systems, blue = Galaxy components, purple = external
simulated systems.

---

## System Overview

### C4 Container Diagram

One CDK app (`infra/`) in `us-east-2` with one stack per component group: 28
stacks in dev. The diagram groups the component stacks, which all follow the same
shape.

```mermaid
graph TD
    subgraph Baseline ["☁️ Galaxy-dev-Baseline — delivered, deployed"]
        HAPI["🌐 galaxy-dev-baseline<br/>API Gateway HTTP API, throttled 50/100"]
        HFN["💚 health Lambda<br/>Python 3.13, galaxy_health.handler"]
    end

    subgraph Foundation ["☁️ Galaxy-dev-Foundation — delivered, deployed"]
        DSQL[("🗄️ Aurora DSQL cluster<br/>shared, single-Region, usage-based")]
        IDEM[("⚡ galaxy-idempotency<br/>DynamoDB on-demand, TTL 24h")]
    end

    subgraph Identity ["☁️ Galaxy-dev-Identity — delivered, deployed"]
        COG["🔑 Cognito user pool galaxy-dev-users<br/>groups admin, customerProjectManager"]
        VP["🛡️ Verified Permissions<br/>Cedar policy store GalaxyIdentity"]
        IAPI["🌐 galaxy-dev-identity<br/>API Gateway HTTP API"]
        IFN["🔐 identity-access Lambda<br/>Python 3.13, TMF672-shaped routes"]
        CUSTOM["🧱 custom-resource Lambdas<br/>migrations, M2M provisioner, seed"]
        SEC["🔒 Secrets Manager<br/>galaxy/dev/identity/* secrets"]
    end

    subgraph Events ["☁️ Galaxy-dev-EventHub — delivered, deployed"]
        BUS[["📨 EventBridge custom bus<br/>TMF688 hub"]]
        DLQ[["📬 per-consumer SQS + DLQ<br/>maxReceiveCount 5"]]
    end

    subgraph Components ["☁️ Component stacks — delivered, deployed"]
        COMPS["🧩 component Lambdas<br/>catalogs, ordering, orchestration, hub, inventory,<br/>party, billing, projects, models, notifications"]
        DUR["⏳ plan-item durable executions<br/>one per plan item"]
        SIMS["🧪 simulators<br/>CPQ, Cosmos, OSO, NRM, inventory, party, email"]
    end

    subgraph Web ["☁️ Galaxy-dev-WebHosting — delivered, deployed"]
        WEB["🖥️ Studio and Portal<br/>S3 + CloudFront + WAF"]
    end

    subgraph Planned ["☁️ Planned"]
        AGENTS["🤖 ADK agents<br/>AgentCore Runtime and Gateway"]
    end

    HAPI -->|proxy integration| HFN
    IAPI -->|proxy integration| IFN
    IFN -->|SQL via IAM auth token| DSQL
    IFN -->|IsAuthorized, fail closed| VP
    IFN -->|GetItem/PutItem idempotency| IDEM
    IFN -.->|verify JWT JWKS RS256| COG
    CUSTOM -->|apply migrations and seed| DSQL
    CUSTOM -->|write generated secrets| SEC
    CUSTOM -->|provision M2M client| COG
    COMPS -->|outbox events| BUS
    BUS -->|fan-out| DLQ
    DLQ -->|consume| COMPS
    COMPS -->|start and signal| DUR
    DUR -->|calls through integration-hub| SIMS
    SIMS -->|signed callbacks| COMPS
    COMPS -->|SQL via IAM auth token| DSQL
    WEB -->|same-origin API paths| COMPS
    AGENTS -.->|MCP tools| COMPS

    classDef delivered fill:#e8f5e9,stroke:#2e7d32,color:#1b3d1e
    classDef planned fill:#eceff1,stroke:#607d8b,color:#263238,stroke-dasharray: 5 5
    class HAPI,HFN,DSQL,IDEM delivered
    class COG,VP,IAPI,IFN,CUSTOM,SEC,BUS,DLQ,COMPS,DUR,SIMS,WEB delivered
    class AGENTS planned
```

**Legend:** green = delivered and deployed, grey dashed = planned.

### C4 Container Diagram Explanation

**Delivered — `Galaxy-dev-Baseline` (Act 1, `add-platform-baseline`, done).**
The smallest live workload that proves the deploy pipeline end to end: an API
Gateway HTTP API (`galaxy-dev-baseline`) with one route, `GET /health`, wired to
a Python 3.13 Lambda (`services/health`). The endpoint is deliberately
unauthenticated — a bounded, throttled liveness probe with no data access and no
side effects — and reports an opaque build identifier. The smoke test
(`npm run smoke`) hits it after deploy. The stack also enforces region
confinement and tagging (`project=galaxy`, `env=dev`, `component=baseline`) via
a CDK aspect, and `cdk-nag` must pass before any deploy.

**Delivered — `Galaxy-dev-Foundation` (shared data infrastructure).** One
Aurora DSQL cluster (single-Region, usage-based so it idles at ≈ $0) shared by
all component groups — tables are namespaced per component — plus the shared
`galaxy-idempotency` DynamoDB table (on-demand, PK `id`, TTL attribute
`expiration`) that backs Powertools-style idempotent commands platform-wide.
Every data-accessing Lambda receives the cluster endpoint as
`GALAXY_DSQL_HOST` and connects with an IAM auth token — no VPC anywhere.

**Delivered as a library — `packages/py-common` (`galaxy_common`, Act 2, done).**
Not a deployed container, but the contract every component is built on:
correlation-aware structured logging (Powertools, `correlation_id` on every
record), TMF base resource and error models, DSQL access with bounded jittered
OCC retry, the transactional outbox with the CloudEvents/TMF688 envelope,
idempotent command handling, handler-side JWT authentication
(`galaxy_common.auth`), the single fail-closed authorization decision path
(`galaxy_common.policy`), secret redaction, and the `tmf_handler` factory whose
auth is **required by default** — a handler constructed without an explicit
`auth=AuthConfig(...)` or `exempt=True` decision raises at construction, so an
anonymous endpoint cannot happen by accident. `services/sample-handler` is
test-only executable documentation of these conventions (no deployed edge).

**Delivered — `Galaxy-dev-Identity` (Act 3, `add-identity-access`).** The
platform's single identity and authorization service:

- **Cognito** user pool `galaxy-dev-users` with a PKCE public client
  (`galaxy-dev-web`, authorization-code grant, no client secret) and a
  confidential M2M client (`galaxy-dev-m2m`, client-credentials grant, secret
  written straight to Secrets Manager by a custom-resource Lambda — it never
  enters CloudFormation state). Seeded groups `admin` and
  `customerProjectManager` map 1:1 to TMF672-shaped `role` resources.
- **Verified Permissions** policy store (namespace `GalaxyIdentity`) with four
  Cedar policies: `adminFullAccess`, `pmReadDemoCollection`,
  `pmReadAssignedDemoRecord` (context-based assignment check), and
  `m2mReadDemoCollection`.
- **One HTTP API** (`galaxy-dev-identity`) serving 15 TMF630-conformant routes
  under `/tmf-api/identityAccessManagement/v1`, dispatched by a single
  identity-access Lambda. Authentication is enforced **handler-side** (RS256
  JWT verification against a cached JWKS) so 401s keep the TMF `Error` body;
  authorization is a single fail-closed `IsAuthorized` call — deny → TMF 403,
  policy-service unavailable → TMF 503, both audited.
- **Custom resources** apply the `identity_*` DSQL migrations (with a
  `schema_migrations` ledger, so re-deploys are no-ops) and seed the demo data
  (groups, two users with generated passwords in Secrets Manager, customers A
  and B, demo records, the PM→customer-A assignment). The seed carries an
  explicit CloudFormation dependency on the migration resource.

**Delivered — event hub and component stacks.** `Galaxy-dev-EventHub` holds the
EventBridge custom bus (the TMF688 hub), per-consumer SQS queues with DLQs
(`maxReceiveCount` 5), the outbox sweeper and DLQ redrive. Each §2.1 component has
its own stack of Lambdas on the shared DSQL cluster. Notifications has a dedicated
cluster. Two pairs of components work together closely:

- **Catalogs and archetypes.** `service-catalog` holds the archetype and modifier
  registry, and `product-catalog` validates each specification's declaration
  against it (ADR-0034, ADR-0035). Both support effective dates, environments and
  approved promotion.
- **Orchestration and the hub.** A pattern step names a system or a capability.
  `integration-hub` resolves a capability to an adapter through effective-dated
  routing rules, and orchestration pins the result on the plan item. With no
  matching rule the step becomes a manual task (ADR-0036 to ADR-0038).

Two models span components:

- **Four dates.** Plan items, sites and milestones carry requested, committed,
  forecast and actual dates. At-Risk and Overdue are derived from them and feed
  jeopardy (ADR-0039 to ADR-0043).
- **Project hierarchy.** An umbrella order rolls up its child orders. A project has
  rollout groups, and releases that release their sites for execution (ADR-0044 to
  ADR-0046).

- **Web hosting.** Each app has its own CloudFront address, which also forwards the
  API paths that app calls. One web ACL protects both (ADR-0048).

**Planned.** The ADK agents on Bedrock AgentCore with their MCP tools.

#### Request Flow Sequence — identity & access

The most critical *delivered* flow: a customer PM signs in through Cognito PKCE
and queries the customer-scoped demo collection. The handler verifies the JWT,
asks Cedar once, fetches the caller's assignments from DSQL, and row-filters
before serialization — the PM never receives unassigned customers' data.

```mermaid
sequenceDiagram
    participant PM as 📊 PM browser
    participant COG as 🔑 Cognito hosted UI
    participant API as 🌐 galaxy-dev-identity API
    participant FN as 🔐 identity-access Lambda
    participant VP as 🛡️ Verified Permissions
    participant DB as 🗄️ Aurora DSQL

    PM->>COG: authorize with S256 code challenge
    COG-->>PM: auth code
    PM->>COG: exchange code + verifier
    COG-->>PM: access token RS256, 60 min
    PM->>API: GET /tmf-api/identityAccessManagement/v1/demoCustomerRecord + Bearer token
    API->>FN: proxy event with X-Correlation-Id
    FN->>FN: verify JWT — RS256 via cached JWKS, iss, aud, exp, token_use=access
    alt token invalid, expired or wrong type
        FN-->>API: 401 TMF Error — MissingToken, InvalidToken, ExpiredToken
        API-->>PM: 401 with TMF Error body
    else token valid
        FN->>DB: fetch caller customer assignments
        DB-->>FN: customer-a
        FN->>VP: IsAuthorized readDemoCollection — principal roles from cognito groups
        alt Cedar allows
            VP-->>FN: allow
            FN->>DB: select records for assigned customers only
            DB-->>FN: customer-a rows
            FN-->>API: 200 TMF collection, X-Correlation-Id echoed
            API-->>PM: 200 JSON — only assigned customer data
        else Cedar denies
            VP-->>FN: deny
            FN->>DB: append audit entry — outcome denied
            FN-->>API: 403 TMF Error
            API-->>PM: 403 with TMF Error body
        else policy service error or timeout
            VP--xFN: error or 3s timeout
            FN->>DB: append audit entry — outcome failed
            FN-->>API: 503 TMF Error — fail closed, never a silent allow
            API-->>PM: 503 with TMF Error body
        end
    end
```

Key properties, all proven by tests (`services/identity-access/tests/`, 114
unit tests) and the Act-3 demo script (`scripts/demo-identity-access.py`):

- **Fail closed everywhere.** A Cedar error, timeout or even an audit-write
  failure still results in a denial — never a silent allow.
- **Assignments are live.** The PM-to-customer assignment lives in DSQL and is
  fetched per decision, so an admin flipping an assignment takes effect for the
  very next request — no redeploy.
- **Idempotent commands.** Every command requires `Idempotency-Key`; duplicates
  return the original result from the shared `galaxy-idempotency` table.
- **Audited.** Security-relevant changes, denials and fail-closed 503s write an
  `identity_audit_entry` row (in the same transaction for changes); the audit
  table is append-only by convention with an admin-only read API.

#### Request Flow Sequence — order orchestration

The heart of the system. One product order becomes a plan; each plan item is its own durable execution;
the coordinator is a plain event-driven Lambda, so nothing lives at order level
and orders can stay open beyond the 1-year durable-execution limit.

```mermaid
sequenceDiagram
    participant CPQ as 🧾 CPQ simulator
    participant PO as 📥 product-ordering
    participant SO as 🧮 service-ordering
    participant ORCH as 🎼 orchestration
    participant HUB as 🔌 integration-hub
    participant EXT as 📡 Cosmos or OSO simulator
    participant BUS as 📨 EventBridge bus

    CPQ->>PO: POST /productOrder TMF622 + Idempotency-Key
    PO->>PO: validate against published catalog version
    PO->>SO: decompose into service order items TMF641
    SO->>ORCH: expand fulfillment patterns into plan items
    ORCH->>ORCH: store orchestration plan in DSQL
    ORCH->>ORCH: plan coordinator starts eligible plan items
    ORCH->>HUB: step call — invoke target system
    HUB->>EXT: vendor-shaped call with idempotency key
    EXT-->>HUB: accepted, will call back
    ORCH->>ORCH: durable wait_for_callback with timeout and jeopardy timer
    EXT->>HUB: completion callback — HMAC or OAuth verified
    HUB->>BUS: item completed event via outbox
    BUS->>ORCH: coordinator consumes, OCC-updates plan
    ORCH->>ORCH: start newly eligible items
    Note over ORCH,EXT: failure path — retries exhausted before PONR
    EXT--xHUB: timeout or failure
    ORCH->>ORCH: saga compensation in reverse order, then fallout task
```

See [`services/orchestration`](../../services/orchestration/README.md) for the
coordinator, jeopardy, fallout and amendment rules.

### Technology Stack

**Runtime & Languages:**

- Python 3.13 (services, workflows, connectors, simulators, agents) — Lambda runtime `python3.13`
- TypeScript ~5.9 (UIs, CDK), Node.js ≥ 22.20
- AWS Lambda Durable Functions (Python SDK) — one execution per plan item
- Google ADK (Python) on Amazon Bedrock AgentCore Runtime *(planned)*

**Frameworks & Libraries (Python, delivered):**

- AWS Lambda Powertools ≥ 3.41 (logging, tracing, metrics, idempotency)
- Pydantic ≥ 2.9 (boundary models)
- aurora-dsql-python-connector ≥ 0.2.7 + psycopg 3 (DSQL via IAM auth tokens)
- cloudevents ≥ 2.2 (TMF688/CloudEvents 1.0 envelope)
- PyJWT ≥ 2.9 with crypto extra (RS256/JWKS JWT verification, `galaxy_common.auth`)
- boto3 (lazy imports so unit tests run anywhere)
- Tooling: `uv` workspace, `ruff`, `mypy --strict`, `pytest` + `hypothesis` + `moto`

**Frameworks & Libraries (TypeScript):**

- AWS CDK (`aws-cdk-lib` 2.278, `cdk-nag` 3.1) — IaC
- React 19, Vite, TanStack Router + Query, shadcn/ui, Vitest, Playwright
- AG Grid, React Flow, Monaco, RJSF *(for the planned Studio designers)*

**Data Storage:**

- Aurora DSQL (domain data; single-Region cluster, usage-based, IAM auth, OCC
  retry, `CREATE INDEX ASYNC`, no `CREATE TYPE` — enums as `text` + `CHECK`)
- DynamoDB (idempotency, callback correlation and TTL key-value; on-demand)
- S3 (project documents)
- No ElastiCache — caching is in-memory per execution environment plus the
  Parameters and Secrets Lambda Extension (a VPC-bound cache is banned)

**Infrastructure:**

- AWS Lambda (scale-to-zero), API Gateway HTTP API v2 with explicit `$default`
  stage (access logs, throttling), EventBridge custom bus + Scheduler
- Amazon Cognito (user pool, PKCE + M2M clients), Amazon Verified Permissions
  (Cedar), AWS AppSync Events for live UI updates *(interface built, ADR-0047;
  the API itself is being added by `add-pm-assignment-and-checklists`)*
- S3 + CloudFront + AWS WAF for frontend hosting
- Everything in `us-east-2`; no VPC, no NAT gateways anywhere

**AI/ML Services (planned):**

- Amazon Bedrock models via bring-your-own-model **profiles** resolved through
  ADK's LiteLLM wrapper — agents reference a profile name (`reasoning`, `fast`),
  never a provider or model ID; API keys live only in Secrets Manager
- MCP tools per component exposed through **AgentCore Gateway**; agents act only
  through those tools
- `galaxy-copilot` supervisor routing over A2A

**Monitoring & Security:**

- CloudWatch Logs and metrics, X-Ray, Powertools structured logs; correlation id
  (`X-Correlation-Id` / `traceparent`) propagated end to end
- Agent execution observability: Langfuse Cloud US traces via the shared
  `packages/agent-tracing` foundation and the `galaxy-factory-tracing`
  opencode plugin (delivered by `add-langfuse-observability`) — see
  [Agent Observability](#agent-observability-langfuse)
- Cognito JWT (RS256) for users, client-credentials for systems; Verified
  Permissions (Cedar) for authorization, fail closed
- Secrets only in Secrets Manager; redaction filter and secret-pattern guard in
  `galaxy_common.secrets`
- `cdk-nag` compliance gate before every deploy; dependency audits per change

---

## Agent Observability (Langfuse)

Delivered by change `add-langfuse-observability` (ADRs 0016/0017). One
observability contract, **two implementations**, one Langfuse Cloud US
project (`https://us.cloud.langfuse.com`), tag-distinguished sources:

| | Product agents | Software factory |
|---|---|---|
| Implementation | `packages/agent-tracing` — shared Python foundation (Langfuse SDK v5 + OpenInference ADK instrumentation) | `.opencode/plugins/galaxy-factory-tracing/` — local opencode plugin (Langfuse JS/TS SDK v6) |
| What it traces | every agent request: trace name, model-profile name, token usage, latency, correlation/order ids, session grouping, user attribution; supervisor→component routing nests automatically | every factory run: one trace per `(change, stage)` segment; each dispatched subagent a distinctly named `agent` observation with nested tool/model calls |
| Trace id | deterministic — seeded from the request's `X-Correlation-Id` (findable from CloudWatch/X-Ray ids and back) | deterministic — `galaxy-factory:<change>:<stage>` (recomputable from a factory-log entry) |
| Tags | `source=product-agent`, `agent=`, `environment=` | `source=factory`, `change=`, `stage=`, `environment=` |
| Credentials | resolved at runtime from the `galaxy/langfuse` Secrets Manager secret by the AgentCore execution role, in memory only | resolved at plugin start via the developer's `aws-toolkit` profile, in memory only |
| Disable | `GALAXY_TRACING_ENABLED=false` | `GALAXY_FACTORY_TRACING_DISABLED=1`, plugin option, or opencode plugin control |

Both sides share: the **one secret** (`galaxy/langfuse`: `publicKey`,
`secretKey`, `baseUrl` — rotation is a `put-secret-value` ops action only, no
deploy; the baseUrl hostname is pinned to `us.cloud.langfuse.com`), the
**fail-closed masking pattern list 1–10** (Langfuse keys, AWS key ids, bearer
tokens, keyword-embedded secrets, connection-string credentials, PEM blocks,
bare tokens, optional email/phone PII — mirrored verbatim, documented in
[`packages/agent-tracing/README.md`](../../packages/agent-tracing/README.md)),
and the **fail-open guarantee**: export is async and best-effort; credential
or platform failures degrade to untraced + a local warning and never fail,
block or slow an agent request or a factory run. Secret values appear in
traces only as `[secret:NAME]` placeholders; a mandatory secret-scan build
gate over fetched traces blocks sign-off on any hit.

```mermaid
flowchart LR
  subgraph dev["Developer machine"]
    OC["opencode + factory"] --> PL["galaxy-factory-tracing plugin"]
  end
  subgraph aws["AWS us-east-2"]
    SM[("Secrets Manager\n galaxy/langfuse")]
    AC["AgentCore Runtime\n ADK agents"] --> FT["agent-tracing foundation"]
  end
  LF["Langfuse Cloud US\n one project, tag-distinguished"]
  PL -- "creds at start (in memory)" --> SM
  FT -- "creds at runtime (in memory)" --> SM
  PL -- "OTLP batch, async, fail-open" --> LF
  FT -- "OTLP batch, async, fail-open" --> LF
```

Non-agent components stay on CloudWatch/X-Ray (unchanged). The product-side
agents are not built yet — the foundation and its reference adoption example
(`packages/agent-tracing-example`) land first; every future agent change
adopts the foundation (zero per-agent tracing code). Demo:
[`docs/demo/add-langfuse-observability.md`](../demo/add-langfuse-observability.md).

---

## System Data Models

### Data Model ER Diagram — identity_tables

The only domain tables that exist today are the seven `identity_*` tables in
the shared DSQL cluster (migrations
`services/identity-access/migrations/0001..0012_*.sql`). Every table uses a
UUID primary key (`gen_random_uuid()`); enums are `text` + `CHECK` (DSQL has no
`CREATE TYPE`); `jsonb` is never filtered or sorted on (not indexable in DSQL),
so filter keys are promoted to typed columns.

```mermaid
erDiagram
    identity_role {
        string id PK "uuid, gen_random_uuid"
        text name UK "admin, customerProjectManager"
        text description
        boolean is_system
        datetime created_at
        datetime updated_at
    }
    identity_user_role {
        string id PK "uuid"
        text user_id "Cognito sub"
        string role_id FK "references identity_role"
        datetime assigned_at
    }
    identity_user {
        string id PK "uuid"
        text user_id UK "Cognito sub"
        text email
        text status "active or disabled, CHECK"
        datetime created_at
        datetime updated_at
    }
    identity_customer_assignment {
        string id PK "uuid"
        text user_id "Cognito sub — the PM"
        text customer_key FK "references identity_demo_customer"
        datetime assigned_at
    }
    identity_demo_customer {
        string id PK "uuid"
        text customer_key UK "e.g. customer-a"
        text name
    }
    identity_demo_customer_record {
        string id PK "uuid"
        text customer_key FK "references identity_demo_customer"
        text title
        string payload "opaque jsonb — never filtered on"
        datetime created_at
    }
    identity_audit_entry {
        string id PK "uuid"
        text actor
        text actor_kind "user or client, CHECK"
        text action
        text target
        text outcome "success, denied or failed, CHECK"
        text correlation_id
        datetime created_at
    }

    identity_role ||--o{ identity_user_role : "granted by"
    identity_user ||--o{ identity_user_role : "holds via Cognito sub"
    identity_demo_customer ||--o{ identity_customer_assignment : "assigned to PMs"
    identity_user ||--o{ identity_customer_assignment : "PM via Cognito sub"
    identity_demo_customer ||--o{ identity_demo_customer_record : "scopes"
```

*(Five async indexes — `0008..0012_idx_*.sql` — cover the role-assignment
lookups, the assignment-by-user lookup, the audit actor and created-time
filters, and the demo-record customer filter. `CREATE INDEX ASYNC` is the only
index form DSQL supports.)*

### Data Model Explanation

- **Identity mirrors Cognito, it does not replace it.** `identity_user.user_id`
  and `identity_user_role.user_id` are the Cognito `sub` — Cognito remains the
  credential and group store; DSQL mirrors directory status (active/disabled)
  and the Galaxy-specific role model. The TMF672-shaped `role` resource maps
  1:1 to Cognito groups; renaming a role migrates members and deletes the old
  group in the same operation.
- **`identity_customer_assignment` is the Cedar scoping source of truth.** The
  authorization helper fetches a user principal's assignments from this table
  on every decision and passes them as Cedar request context
  (`context.assignedCustomers.contains(context.targetCustomer)`), so an
  assignment change is effective for the very next policy decision.
- **`identity_demo_customer_record` proves the row-filtering pattern** every
  future customer-scoped resource will use: the handler filters by the
  caller's assignments *before serialization*, so unassigned data never leaves
  the service. The `payload` column is opaque `jsonb` — a deliberate
  demonstration of the DSQL rule that `jsonb` is not indexable; the typed
  `customer_key` column is the filter key.
- **`identity_audit_entry` is append-only by convention** — no update or delete
  API surface exists. Change audit rows are written in the same DSQL
  transaction as the change itself; denial and fail-closed rows are written by
  the decision helper. It carries the `correlation_id` so a trace follows a
  request across the platform.
- **Data flows outward, not inward.** Galaxy *updates* the external inventories
  (party, product, service, resource) but never owns them; the
  `inventory-sync` component keeps a local projection as a read model. Domain
  events flow through the transactional outbox: an event row is written in the
  same DSQL transaction as the state change, published right after commit, and
  a scheduled sweeper republishes anything left unpublished.
- **Ownership convention:** one shared DSQL cluster, tables namespaced per
  component (`identity_*`, `product_order_*`, `orchestration_plan_*` and so on). Idempotency keys live in DynamoDB, not DSQL.

---

## API Endpoints

All component APIs follow **TMF630 conventions**: `id`/`href`/`@type` identity
fields, `offset`/`limit` paging with `X-Total-Count` and `X-Result-Count`
headers, `fields=` attribute selection, `PATCH` with
`application/merge-patch+json`, the TMF `Error` schema, `Idempotency-Key` on
every command, and `X-Correlation-Id` on every request and response. Contracts
are OpenAPI 3.1 in `contracts/openapi/`, linted with Redocly CLI.

### Public API Endpoints

**Identity & access — `galaxy-dev-identity`** (base path
`/tmf-api/identityAccessManagement/v1`; contract
`contracts/openapi/identity-access.yaml`; Cognito bearer required on every
route):

- `GET /role`, `POST /role`, `GET /role/{id}`, `PATCH /role/{id}` — TMF672-shaped named roles *(admin only)*
- `GET /userRole`, `POST /userRole`, `GET /userRole/{id}`, `DELETE /userRole/{id}` — TMF672-shaped role assignments *(admin only)*
- `GET /user`, `GET /user/{id}`, `POST /user/{id}/deactivate` — Galaxy-extended user directory mirror *(admin only)*
- `GET /customerAssignment`, `POST /customerAssignment`, `GET /customerAssignment/{id}`, `DELETE /customerAssignment/{id}` — PM-to-customer assignments, the Cedar scoping source of truth *(admin only)*
- `GET /auditEntry`, `GET /auditEntry/{id}` — admin-readable audit trail, filterable by actor/action/outcome and a created-time window *(admin only)*
- `GET /demoCustomer`, `GET /demoCustomer/{id}` — seeded customer registry *(Cedar decision per call)*
- `GET /demoCustomerRecord`, `GET /demoCustomerRecord/{id}` — customer-scoped demo collection, row-filtered by the caller's assignments *(Cedar decision per call)*

### Internal API Endpoints

**Health — `galaxy-dev-baseline`** (contract `contracts/openapi/health.yaml`):

- `GET /health` — platform liveness probe; `200` with an opaque build
  identifier when the handler self-test passes, `500` with a TMF-shaped error
  otherwise. Deliberately unauthenticated (a liveness probe must answer when
  identity infrastructure is unhealthy), GET-only, no data access, no side
  effects, throttled 50 rps / 100 burst. Not a TMF resource. *(system internal —
  smoke-test target)*

### Component APIs

Each component has its own HTTP API with the same conventions. The contracts in
[`contracts/openapi/`](../../contracts/openapi/) are authoritative.

| Component | TMF shape |
|---|---|
| `product-catalog` | TMF620, plus promotion requests and reference data |
| `service-catalog` | TMF633, plus fulfillment patterns, archetypes, modifiers and reference data |
| `product-ordering` | TMF622, TMF679 |
| `service-ordering` | TMF641 |
| `orchestration` | TMF701, plus fallout tasks, manual tasks and order status |
| `integration-hub` | TMF652 / TMF640 southbound, plus systems, mappings, capabilities, adapters and routes |
| `inventory-sync` | TMF637, TMF638, TMF639 |
| `party-account` | TMF629, TMF632, TMF666 |
| `billing-bridge` | TMF666 / TMF678 shapes |
| `project-management` | TMF701, TMF697, TMF646, TMF667-shaped documents, plus `customerProject`, rollout groups and releases |
| `event-hub` | TMF688 hub/listener |
| `model-registry`, `notifications` | internal, TMF630 style |

Exposing each contract as MCP tools through AgentCore Gateway is planned.

**Authentication & user management** are centralized in the delivered
identity-access API above: Cognito authorization-code + PKCE for browser users,
client-credentials for machine clients, and one shared `cognitoBearer` security
scheme referenced by every component contract.

---

## Deployment Architecture

**One CDK app, one stack per component group** (`infra/`, TypeScript,
`aws-cdk-lib` 2.278), deployed to the **dev environment in `us-east-2`** with
profile `aws-toolkit`. Deploy order is enforced by stack dependencies:
Foundation → Identity → ComponentIdentities → EventHub → components.

- **Compliance gate before deploy:** `cdk-nag` (AwsSolutions ruleset) must pass;
  every suppression is acknowledged with a written reason on the construct
  (e.g. handler-side auth instead of a gateway authorizer, MFA off for the
  showcase, Python 3.13 vs. the runtime cdk-nag compares against).
- **Region confinement:** a CDK aspect fails the deploy if any resource targets
  a region other than `us-east-2` (the only exception is CloudFront-required
  resources in `us-east-1`, none exist yet).
- **Tagging:** every taggable resource carries `project=galaxy`, `env=dev`,
  `component=<component-group>`, enforced by an aspect.
- **Shared constructs:** `GalaxyPythonFunction` (Python 3.13, bundling image,
  Powertools layer conventions, scoped least-privilege inline policies) and
  `GalaxyHttpApi` (HTTP API v2, explicit `$default` stage with access logs and
  throttling, optional JWT authorizer seam) keep every stack consistent.
- **Migrations at deploy time, not by hand:** the identity stack applies its
  DSQL migrations through a `Custom::GalaxyMigrations` resource with a
  `schema_migrations` ledger (idempotent — re-deploys are no-ops); the seed
  custom resource depends on it explicitly. Generated secrets (M2M client
  secret, seeded user passwords) go straight to Secrets Manager and never
  enter CloudFormation state, outputs or logs.
- **Cost posture — idle ≈ $0:** every deployed service is usage-based or
  on-demand (Lambda, API Gateway HTTP, DSQL ACU-seconds, DynamoDB
  PAY_PER_REQUEST, Cognito, Verified Permissions, Secrets Manager). No
  hourly-charged resource exists; any future one needs an ADR and human
  approval (AGENTS.md §7). Dev teardown (`cdk destroy`) removes everything —
  deletion protection is off in dev by design.
- **Verification:** `npm run smoke` hits the live health endpoint after deploy;
  each change's demo script (e.g. `scripts/demo-identity-access.py` for Act 3)
  plays its act against the deployed environment and asserts every expected
  result. Runbooks live in `docs/runbooks/`, demos in `docs/demo/`.

---

## Document Metadata

| Field | Value |
|---|---|
| Document | `docs/architecture/architecture-brief.md` |
| Generated | 2026-12-04, refreshed 2026-12-28 |
| Repository | Galaxy 2.0, `main` |
| Sources | `AGENTS.md` (§1, §2, §5, §7), `docs/roadmap/platform-foundations.md`, `services/identity-access/` (code, migrations, README), `packages/py-common/`, `services/health/`, `services/sample-handler/`, `infra/lib/` (baseline-, foundation-, identity-stack), `contracts/openapi/`, `openspec/specs/` (platform-baseline, py-common), `docs/demo/`, `docs/runbooks/`, `CHANGELOG.md` |
| Diagram tooling | Mermaid `graph TD`, `sequenceDiagram`, `erDiagram` — standard syntax, no C4-plugin constructs |
| Status honesty | Planned elements are marked in every diagram: the ADK agents with AgentCore Gateway |