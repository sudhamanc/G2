# Design

## Context

See `proposal.md` — Why. The repo is greenfield: no `infra/` app, no workspace tooling, nothing deployed. AGENTS.md §5 (stack: CDK TypeScript, API Gateway HTTP API + Lambda, us-east-2, Free plan) and §7 (hard AWS constraints) are decided and binding. This is change 1 of the `platform-foundations` roadmap (`docs/roadmap/platform-foundations.md`); changes 2–4 (`add-py-common-library`, `add-identity-access`, `add-event-hub`) add stacks into the same CDK app and packages into the same workspaces, so the skeleton's shape matters more than its contents.

Constraints that shape this design:

- Every deployed resource must carry `project=galaxy`, `env=dev`, `component=<group>` and pass `cdk-nag` with zero findings before any resource is created.
- Region confinement to `us-east-2` must be enforced by validation, not by convention.
- Idle cost must stay near zero: no always-on or hourly-charged resources, no VPC/NAT.
- The health endpoint is intentionally unauthenticated for this change (recorded proposal assumption); `add-identity-access` (change 3) adds the Cognito JWT authorizer, and the stack must absorb that as a small change, not a refactor.
- Repo tooling must pick up new component folders automatically (uv workspace globs, npm workspace globs, glob-driven root scripts).

## Goals / Non-Goals

**Goals:**

- A CDK app skeleton whose layout (`bin/` entry, one stack file per component group, shared `constructs/`) is the one later changes extend without restructuring.
- A `Galaxy-dev-Baseline` stack containing the smallest possible live workload: HTTP API → Lambda health handler, as the smoke-test target and the first end-to-end proof.
- Machine-enforced gates that run at synth time (before any resource exists): region confinement, required tags, cdk-nag zero findings.
- Root `lint` / `typecheck` / `test` / `smoke` commands that discover workspaces by glob, so new folders need no tooling change.
- A design seam where change 3 attaches a Cognito JWT authorizer to the shared HTTP-API construct without touching the health stack's structure.

**Non-Goals (design-level boundaries beyond the proposal's scope list):**

- No shared foundation stack in this change (Cognito, event bus, DSQL, DynamoDB arrive in changes 3–4); the baseline stack must not pre-create or reserve any of them.
- No CI/CD pipeline: deploys are run locally by a human through the approval prompt (AGENTS.md §4.4).
- No authentication, authorization, events, data stores, UIs, agents or simulators.
- No production or multi-environment story; `dev` only, `RemovalPolicy.DESTROY` allowed.

## Decisions

1. **One CDK app, one stack per component group, baseline as a single stack.** `infra/bin/galaxy.ts` is the app entry; `infra/lib/baseline-stack.ts` is the first stack (`Galaxy-dev-Baseline`). Later changes add sibling stack files (`foundation-stack.ts`, `<group>-stack.ts`, `web-stack.ts`) into the same app; the app entry instantiates each with the same pinned environment. *Alternative considered:* one monolithic stack — rejected because the spec requires independently deployable units per component group and later changes would force a restructuring.
2. **Region confinement by construction plus a synth-time validation aspect.** Every stack is instantiated with `env: { account: CDK_DEFAULT_ACCOUNT, region: 'us-east-2' }` — no env-less stacks are allowed. A custom aspect in the app entry walks every stack and fails synth, naming the offending stack and region, if any stack or resource targets another region. This satisfies "deployment validation fails before any resource is created". *Alternative considered:* relying only on the pinned `env` — rejected because a future stack could pass a cross-Region property or a different env; the aspect makes the guard explicit and testable.
3. **Tagging via app-level defaults plus a synth-time required-tags aspect.** `Tags.of(app)` sets `project=galaxy` and `env=dev`; each construct applies `component=<group>` through `Tags.of(construct)`. A `RequiredTagsCheck` aspect fails synth if any taggable resource lacks one of the three tags, naming the resource and the missing tag. *Alternative considered:* post-deploy tag audit — rejected because it discovers violations after resources exist; the spec's gate semantics ("fails and names the resource") are better served at synth time.
4. **Compliance gate = cdk-nag `AwsSolutionsChecks` applied to the app, enforced through synth.** Nag errors fail `cdk synth`, and deploy runs only after a clean synth, so "no resources are created when the scan fails" holds by construction. A root script (`npm run infra:check`) runs synth with nag as the single-command scan. Suppressions are allowed only with a written reason and are reviewed like code. *Alternative considered:* a separate lint pass (e.g. cfn-nag on templates) — rejected; CDK-native nag sees construct context and is the convention in the `galaxy-aws-deploy` skill.
5. **Health workload = API Gateway HTTP API + one Python 3.13 arm64 Lambda, built from two shared constructs.** `GalaxyHttpApi` and `GalaxyPythonFunction` live in `infra/lib/constructs/` from day one, because every later component reuses them. `GalaxyHttpApi` takes an **optional** authorizer property; the baseline passes none, and change 3 adds a Cognito JWT authorizer by setting that property and moving routes — no stack restructuring. The health route stays public until `add-identity-access` revisits exposure (proposal assumption). *Alternative considered:* inline resources in the baseline stack — rejected; it would make the auth retrofit and every later component's API a copy-paste job.
6. **Health response contract: `version` from a synth-time-injected environment variable; self-test with a forced-failure toggle.** The handler returns `{"status":"ok","version":"<non-empty>"}`; `version` is injected at synth time (build identifier) so it is never hard-coded in code. A reserved env toggle (set only in tests) forces the internal self-test to fail, producing 500 with a TMF-Error-shaped body (`code`, `reason` non-empty) — this is how the spec's failure scenario is testable without breaking production behavior.
7. **Repo tooling: uv workspace + npm workspaces with glob members; glob-driven root scripts.** Root `pyproject.toml` declares `[tool.uv.workspace]` members `services/*`, `packages/py-common`, `agents/*`, `simulators/*`; root `package.json` declares npm workspaces `infra`, `apps/*`, `packages/ui-kit`, `packages/api-clients`. Root `lint`/`typecheck`/`test` scripts enumerate workspaces by the same globs (not by a maintained list), run each workspace's tools, aggregate all failures, name the failing workspace and test, and exit non-zero if any failed. This is what makes "new workspaces picked up automatically" true. *Alternative considered:* a maintained list of workspaces in the root scripts — rejected; it violates the auto-pickup requirement.
8. **Smoke test = a script that reads the deploy outputs file and polls.** `scripts/smoke-test` reads the health URL from `cdk-outputs.dev.json` (or takes a URL argument), polls `GET` until status 200 or a timeout (default ~120 s), exits 0 on success and non-zero on timeout with a clear "did not become healthy" message. It is the deploy gate for this and future changes.
9. **No ADRs required; one flagged deviation.** Every decision above sits inside AGENTS.md §2/§5/§7, so no ADR is written (per the handoff instruction). The one deviation from a general standard is that the health endpoint is **unauthenticated**, contrary to AGENTS.md §8.6 ("every API is authenticated"). This is a recorded proposal assumption, scoped to a no-data, no-side-effect liveness probe, and explicitly deferred to `add-identity-access`; it is flagged here and in Security for the security reviewer rather than blocked on.

## Risks / Trade-offs

- [Unauthenticated public endpoint] → Accepted per proposal assumption; the endpoint exposes only `status`/`version`, has no data access and no side effects. Mitigation: `add-identity-access` must revisit exposure (roadmap records this); the security reviewer gets an explicit flag in the Security section.
- [Synth-time gates slow iteration] → Nag + two aspects run on every synth; acceptable at this scale, and it is exactly the "fail before resources exist" semantics the spec requires.
- [Shared constructs evolve under later changes] → `GalaxyHttpApi`/`GalaxyPythonFunction` are deliberately minimal now; later changes extend properties (authorizer, logging) rather than fork them. Construct ID changes cause resource replacement (aws-cdk guidance), so IDs are chosen once, carefully, and `cdk diff` is always run before deploy.
- [Glob-driven root scripts may over-match empty or partial folders] → Scripts skip folders without the expected marker files (e.g. `pyproject.toml` / `package.json`), so scaffolding in progress does not break the run.
- [Lambda cold start delays the first smoke poll] → Smoke test polls with retries until timeout instead of a single request; Python handler kept minimal to bound cold start.
- [Bootstrap dependency] → First deploy needs `cdk bootstrap` in us-east-2, which requires human approval; preflight in the deploy procedure checks for it and fails early with a clear message.

## Migration Plan

Greenfield — no data or state to migrate.

1. Preflight: `aws sts get-caller-identity --profile aws-toolkit`; confirm CDKToolkit is bootstrapped in us-east-2 (bootstrap needs human approval if missing).
2. `npm run infra:check` (synth + nag + region/tag aspects) must pass with zero findings.
3. `npx cdk diff` — review, then `npx cdk deploy Galaxy-dev-Baseline` (human approval prompt per §4.4), writing `cdk-outputs.dev.json`.
4. Run the smoke test against the reported URL; then re-run deploy to confirm "no changes" (idempotency scenario).
5. Rollback: CloudFormation rolls back failed deploys automatically; full teardown is `npx cdk destroy Galaxy-dev-Baseline` only on human decision (§4.4).

## Open Questions

- Version source for the `version` field: git SHA vs workspace package version — either satisfies "non-empty string"; deferrable to the technical designer.
- Smoke-test default timeout and poll interval (120 s / 5 s assumed) — tunable without spec impact.
- Whether the minimal health OpenAPI description in `contracts/openapi/` is hand-written or generated — deferrable.

## High-level design

### Component view

```mermaid
flowchart TB
  subgraph repo["Repository (local, human-run)"]
    ROOT["Root scripts\nlint / typecheck / test / smoke\n(glob-driven workspace discovery)"]
    subgraph tooling["Workspace tooling"]
      UV["uv workspace\nservices/* packages/py-common\nagents/* simulators/*"]
      NPM["npm workspaces\ninfra apps/* packages/ui-kit\npackages/api-clients"]
    end
    subgraph infra["infra/ — CDK app (TypeScript)"]
      BIN["bin/galaxy.ts\npins env us-east-2 + aspects:\nregion confinement, required tags"]
      BASE["lib/baseline-stack.ts\nGalaxy-dev-Baseline  [NEW]"]
      CONS["lib/constructs/\nGalaxyHttpApi, GalaxyPythonFunction  [NEW]"]
      LATER["foundation / group / web stacks\n(changes 2–4)  [FUTURE — not created here]"]
    end
    HANDLER["services/health/\nPython 3.13 Lambda handler  [NEW]"]
    NAG["cdk-nag AwsSolutionsChecks\n+ RequiredTagsCheck aspect\n(gate: synth fails on any finding)"]
    SMOKE["scripts/smoke-test\npolls health URL until 200"]
  end

  subgraph aws["AWS us-east-2 (dev)"]
    APIGW["API Gateway HTTP API\n(unauthenticated in this change)"]
    LAMBDA["Lambda (Python 3.13, arm64)\nhealth handler"]
    LOGS["CloudWatch Logs\n(14-day retention)"]
  end

  ROOT --> UV & NPM
  NPM --> BIN
  BIN --> BASE
  BASE --> CONS
  BIN -. instantiates later .-> LATER
  BASE --> HANDLER
  BIN --> NAG
  APIGW -->|GET /health| LAMBDA
  LAMBDA --> LOGS
  SMOKE -->|GET until 200| APIGW
  SMOKE -. reads cdk-outputs.dev.json .-> BASE
```

Solid = created by this change; dashed = reserved shape for later changes, not built here.

### Responsibilities and TMF mapping

This change creates no TMF resources and touches no §2.1 component. The table records that explicitly so later changes can validate against it.

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `infra/` CDK app | Deploy target skeleton; pins region, applies tagging/nag/region aspects; one stack per component group | — (not a TMF component) | `platform-baseline` (non-§2.1) |
| `Galaxy-dev-Baseline` stack | Deploys the health workload and nothing else (component-group isolation) | — | `platform-baseline` |
| Health Lambda (`services/health/`) | Liveness probe: returns `status`/`version`; self-test failure → TMF-Error-shaped 500 | — (internal endpoint, not a TMF resource; no TMF630 contract) | `platform-baseline` |
| Root tooling (uv + npm workspaces, root scripts) | One-command lint/typecheck/test across all workspaces; auto-discovery of new folders | — | `platform-baseline` |
| Smoke-test script | Post-deploy gate: poll health endpoint until 200 or timeout | — | `platform-baseline` |

### Key flows

**Sync path — deploy and smoke test (the demo path):**

```mermaid
sequenceDiagram
  participant Dev as Human (local)
  participant CDK as CDK CLI (infra/)
  participant Aspects as Region/Tag/Nag aspects
  participant CFN as CloudFormation (us-east-2)
  participant API as API Gateway HTTP API
  participant Fn as Health Lambda
  participant Smoke as scripts/smoke-test

  Dev->>CDK: npm run infra:check (synth)
  CDK->>Aspects: evaluate every stack/resource
  Aspects-->>CDK: zero findings (else synth fails, nothing deployed)
  Dev->>CDK: npx cdk deploy Galaxy-dev-Baseline (approval prompt)
  CDK->>CFN: create/update stack
  CFN-->>CDK: CREATE_COMPLETE + outputs (health URL)
  CDK-->>Dev: writes cdk-outputs.dev.json, prints URL
  Dev->>Smoke: run smoke test
  loop until 200 or timeout
    Smoke->>API: GET /health
    API->>Fn: invoke
    Fn-->>API: 200 {"status":"ok","version":"..."}
  end
  Smoke-->>Dev: exit 0
  Note over Dev,CFN: Re-run deploy → "no changes" (idempotency)
```

**Async path:** none in this change. No events, queues or durable executions exist yet (event hub arrives in `add-event-hub`); the baseline deliberately has no asynchronous flow to design.

**Failure paths:**

```mermaid
sequenceDiagram
  participant Dev as Human (local)
  participant CDK as CDK CLI
  participant Aspects as Region/Tag/Nag aspects
  participant CFN as CloudFormation
  participant API as API Gateway
  participant Fn as Health Lambda
  participant Smoke as smoke-test

  rect rgb(255, 235, 235)
    Note over Dev,CFN: Gate failure (compliance / region / tags)
    Dev->>CDK: synth
    CDK->>Aspects: evaluate
    Aspects-->>CDK: FAIL — names flagged pattern / offending resource+region / missing tag
    CDK-->>Dev: non-zero exit; NO resources created
  end

  rect rgb(255, 235, 235)
    Note over API,Smoke: Health self-test failure
    API->>Fn: invoke
    Fn-->>API: 500 {"code":"...","reason":"..."} (TMF Error shape)
  end

  rect rgb(255, 235, 235)
    Note over Smoke: Unreachable endpoint
    Smoke->>API: GET /health (retries)
    Smoke-->>Smoke: timeout → exit non-zero, "did not become healthy"
  end
```

### Events

None. The baseline produces and consumes no events; the EventBridge bus, CloudEvents envelope and outbox arrive with `add-event-hub`. The smoke test and health endpoint are request/response only.

### Data ownership

None. No tables (DSQL arrives with later changes), no DynamoDB, no S3. The only persisted artifacts are CloudFormation stack state (owned by AWS, per stack) and the local `cdk-outputs.dev.json` (a deploy artifact, git-ignored or committed per the technical designer's choice — it contains no secrets).

### Integration

No external systems are touched. No simulators, no connectors, no callbacks. The single HTTP edge is the health endpoint, which Galaxy itself owns and serves.

### Agents and MCP

None. No MCP tools, no ADK agents, no model profiles in this change.

### Security

- **Trust boundaries:** one — public internet → API Gateway HTTP API → Lambda. The Lambda has no VPC attachment, no network egress beyond AWS service endpoints, and no data stores.
- **Authn/AuthZ:** none in this change (recorded proposal assumption; deviation from AGENTS.md §8.6, flagged for the security reviewer). Design seam: `GalaxyHttpApi` accepts an optional authorizer; change 3 attaches a Cognito JWT authorizer and revisits the health route's exposure. The endpoint is scoped to be harmless while unauthenticated: no data, no side effects, no secrets, no PII in request or response.
- **Secrets:** none exist; none may be introduced. Lambda configuration is environment variables only.
- **IAM:** one Lambda execution role with least privilege (CloudWatch Logs write only); no IAM users; `cdk-nag` clean.
- **Data classification:** the health response contains only `status` and `version` — public-class information. Logs contain request metadata only; no PII.
- **Input validation:** the endpoint accepts `GET` only; API Gateway rejects other methods at the edge.

### NFRs

| NFR | Target |
|---|---|
| Health GET latency | p50 < 300 ms warm; < 2 s worst-case cold start (minimal Python handler) |
| Showcase volumes | Smoke test only: a handful of requests per deploy; negligible load |
| Availability | Dev best-effort; no SLA. CloudFormation rolls back failed deploys |
| Deploy idempotency | Re-deploy with unchanged definition reports no changes (CloudFormation/CDK guarantee; verified by `cdk diff`) |
| **Idle cost** | **≈ $0.** Deployed inventory: API Gateway HTTP API (per-request), Lambda (per-request/GB-s), CloudWatch Logs (per-GB ingestion, 14-day retention). No EC2/ECS/Fargate, no NAT/VPC, no ElastiCache, no provisioned concurrency, no always-on or hourly-charged service. No service in the inventory carries an hourly charge |

### AWS fit

Services used: AWS Lambda, Amazon API Gateway (HTTP API), CloudWatch Logs — all Free-plan, all Regional, all VPC-free.

- Region: every resource in `us-east-2`; the app pins `region: 'us-east-2'` and the validation aspect rejects anything else before deploy. No `us-east-1` resources (the CloudFront exception does not apply yet — no web stack in this change).
- No banned services: no Lambda@Edge, StackSets, MSK, Kinesis, MQ, ElastiCache, NAT gateways, cross-Region features.
- CLI profile `aws-toolkit` throughout; `cdk-nag` clean; tagging mandatory; no IAM users created.
- Confirmed compliant with AGENTS.md §7. No deviation requiring an ADR.

### For detailed design

Questions the technical designer must answer (left deliberately open here):

1. Exact construct APIs for `GalaxyHttpApi` (optional authorizer property shape) and `GalaxyPythonFunction` (bundling: `uv` export + aarch64 wheels vs Docker fallback; log retention; alias strategy for later durable functions).
2. Implementation of the `RegionConfinementCheck` and `RequiredTagsCheck` aspects (CDK Aspect API, error messages naming resource + region / missing tag) and the initial cdk-nag suppression list (expected: none or minimal, each with a written reason).
3. Root script implementation (Node vs shell), per-workspace tool invocation (`ruff`, `mypy --strict`, `pytest`, `tsc --strict`, eslint), and the skip-rule for folders lacking marker files.
4. Health handler details: self-test mechanism and the forced-failure toggle, TMF-Error-shaped 500 body fields, `version` injection (synth-time env var source), and the minimal `contracts/openapi/` description for the endpoint.
5. `infra/` project specifics: `cdk.json` app command, `tsconfig.json`, npm workspace wiring, `cdk.context.json` commitment, `.gitignore` additions (`cdk.out/`, `node_modules/`, `.venv/`, outputs file policy).
6. Smoke-test script language and CLI (argument vs outputs-file reading), timeout/interval defaults.

## Detailed design

All AWS SDK / CDK / cdk-nag / uv API shapes in this section were verified against current docs (aws-cdk-lib v2.278, cdk-nag v3.1.0, uv current) before writing; nothing is designed from memory.

### Contracts

**Created:** `contracts/openapi/health.yaml` — OpenAPI 3.1, linted with `npx --yes @redocly/cli lint` (0 errors, 0 warnings).

- One operation: `GET /health` (`operationId: getHealth`). Responses: `200` (`HealthStatus`: `status` const `"ok"`, `version` non-empty string), `429` (stage throttle — the only 4XX the endpoint can produce), `500` (`HealthError`: TMF `Error` subset — `code` and `reason` required and non-empty, plus `message`, `status`).
- Root-level `security: []` explicitly declares the endpoint unauthenticated (recorded proposal assumption) instead of leaving security undefined; the description states `add-identity-access` revisits exposure.
- No TMF conventions: no `id`/`href`, no pagination headers, no `Idempotency-Key` (safe `GET`), no `X-Correlation-Id` requirement yet (correlation middleware arrives with `galaxy_common` in change 2). This is deliberate — the proposal's Impact section lists no TMF contracts, and inventing TMF resources here would contradict it.
- **Versioning:** the file carries `info.version: 1.0.0`; it is hand-written (not generated) because it describes one internal endpoint with no shared schemas to generate from. No generated API client is needed — the smoke test calls it with plain `fetch`.

**Not created:** `contracts/asyncapi/` — the change emits and consumes no events (proposal Impact; the first AsyncAPI contract arrives with `add-event-hub`). Stated explicitly per the exit criteria.

### Data model

**None.** No DSQL tables, no DynamoDB tables, no S3 buckets (proposal Impact). Consequently: no outbox rows, no idempotency or callback-correlation tables, no OCC hot spots, no TTL keys. The only persisted state is CloudFormation stack state (AWS-owned) and the local `infra/cdk-outputs.dev.json` deploy artifact — git-ignored (`.gitignore` already covers `infra/cdk-outputs*.json`), contains no secrets, and is safe to leave uncommitted.

### Workflows

**None.** No Lambda Durable Functions executions in this change — the first durable execution arrives with the orchestration change. No callbacks, wait-for-conditions, compensation, PONR, jeopardy timers or rollover guards exist to design. The health handler is a plain request/response Lambda.

### Infrastructure: CDK app (`infra/`)

**File layout created by this change:**

```text
infra/
  package.json                  # npm workspace "@galaxy/infra"
  tsconfig.json                 # strict, ES2022, NodeNext
  cdk.json                      # app: "npx tsx bin/galaxy.ts"; context: { "env": "dev" }
  bin/
    galaxy.ts                   # app entry: tags, aspects, nag, stack instantiation
  lib/
    baseline-stack.ts           # Galaxy-dev-Baseline
    aspects.ts                  # RegionConfinementCheck, RequiredTagsCheck
    build-version.ts            # synth-time BUILD_VERSION resolution
    constructs/
      galaxy-http-api.ts        # GalaxyHttpApi
      galaxy-python-function.ts # GalaxyPythonFunction (+ uv local bundling)
  test/
    baseline-stack.test.ts      # Template.fromStack assertions
    aspects.test.ts             # gate-failure tests
```

Later changes add sibling stack files (`foundation-stack.ts`, `<group>-stack.ts`, `web-stack.ts`) and constructs into the same app without restructuring (HLD Decision 1).

**App entry (`bin/galaxy.ts`):**

```ts
const app = new cdk.App();
Tags.of(app).add('project', 'galaxy');
Tags.of(app).add('env', 'dev');
Aspects.of(app).add(new RegionConfinementCheck('us-east-2'));
Aspects.of(app).add(new RequiredTagsCheck(['project', 'env', 'component']));
Validations.of(app).addPlugins(new AwsSolutionsChecks(app));   // cdk-nag v3 API

new BaselineStack(app, 'Galaxy-dev-Baseline', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
});
```

Stack naming follows the `Galaxy-<env>-<Name>` convention (galaxy-aws-deploy skill). Every stack is instantiated with an explicit pinned `env`; env-less stacks are rejected by the aspect below.

**`RegionConfinementCheck` aspect** (answers HLD question 2, part 1). Implements `IAspect` (`visit(node: IConstruct)`), added via `Aspects.of(app)` so it runs during synth — before any resource exists:

```ts
visit(node: IConstruct): void {
  if (!Stack.isStack(node)) return;
  const region = (node as Stack).region;
  if (region === undefined || Token.isUnresolved(region) || region !== this.allowedRegion) {
    throw new Error(
      `Region confinement violation: stack '${node.node.path}' targets region ` +
      `'${region ?? '<environment-agnostic>'}'; only '${this.allowedRegion}' is allowed (AGENTS.md §7).`);
  }
}
```

Verified API facts: `Stack.isStack()` is the supported type test; `Stack.region` returns the concrete region or an unresolved token for environment-agnostic stacks. Throwing inside `visit` fails synth, so "validation fails before any resource is created" holds by construction, and the message names the offending stack and its region (spec scenario).

**`RequiredTagsCheck` aspect** (HLD question 2, part 2). For every taggable construct it checks the *effective* tags — the merge of the containing stack's tags and the construct's own tags, because CloudFormation applies stack tags to all taggable resources at deploy time:

```ts
visit(node: IConstruct): void {
  if (!TagManager.isTaggable(node)) return;
  const stack = Stack.of(node);
  const effective = {
    ...(TagManager.of(stack)?.tagValues() ?? {}),
    ...(TagManager.of(node)?.tagValues() ?? {}),
  };
  for (const key of this.required) {
    if (!effective[key]) {
      throw new Error(`Required tag '${key}' is missing on '${node.node.path}' (component group '${...}').`);
    }
  }
}
```

Verified API facts: `TagManager.isTaggable(construct)` (static), `TagManager.of(construct)`, `TagManager.tagValues()` (renders current tags readably). `project`/`env` come from `Tags.of(app)` (applied to every stack); `component` is applied once per stack — `Tags.of(stack).add('component', 'baseline')` in `BaselineStack` — because one stack = one component group and construct-level tags do not propagate down the tree. The error names the construct path and the missing tag (spec scenario "Missing tag fails the check").

**cdk-nag (v3) and the suppression list** (HLD question 2, part 3). cdk-nag 3.x replaced `NagSuppressions` with CDK's native `Validations.of(construct).acknowledge({ id, reason })`; the pack is added with `Validations.of(app).addPlugins(new AwsSolutionsChecks(app))`. Nag errors fail `cdk synth`, and deploy runs only after a clean synth, so "no resources are created when the scan fails" holds.

Expected findings for the baseline and their disposition:

| Rule | Fires? | Disposition |
|---|---|---|
| `AwsSolutions-APIG1` (no access logging) | would fire | **Remediated, not suppressed:** `HttpStage` gets `accessLogSettings` to a 14-day-retention log group |
| `AwsSolutions-APIG4` (no authorization) | **fires** — the health API is intentionally unauthenticated | **The one suppression**, acknowledged on the API construct with reason: *"Health probe is intentionally unauthenticated for the add-platform-baseline change (recorded proposal assumption); no data, no side effects; exposure revisited in add-identity-access."* |
| `AwsSolutions-L1` (non-latest runtime) | no — `python3.13` is the latest Python runtime | clean |
| `AwsSolutions-IAM4` / `IAM5` (managed policies / wildcards) | no — CDK's generated execution role uses scoped inline policies | clean |
| `AwsSolutions-COG4` | unlikely (REST-API rule); if it fires on the HTTP API route, acknowledge with the same reason as APIG4 | conditional |

Initial suppression list: exactly one entry (`AwsSolutions-APIG4`), with the written reason above. Any later suppression needs a written reason and code review like any other change.

**`GalaxyHttpApi` construct** (`lib/constructs/galaxy-http-api.ts`, answers HLD question 1, part 1):

```ts
export interface GalaxyHttpAuthorizerConfig {
  readonly jwtIssuer: string;     // Cognito user-pool issuer URL (set by change 3)
  readonly jwtAudience: string[];
}

export interface GalaxyHttpApiProps {
  readonly component: string;                       // component-group tag value
  readonly apiName: string;
  readonly description?: string;
  readonly authorizer?: GalaxyHttpAuthorizerConfig; // optional seam — change 3 sets it
  readonly corsPreflight?: CorsPreflightOptions;
  readonly throttle?: { readonly rateLimit: number; readonly burstLimit: number };
}

export class GalaxyHttpApi extends Construct {
  public readonly api: HttpApi;    // owning stack adds routes via api.addRoutes(...)
  public readonly stage: HttpStage;
}
```

Implementation (verified against aws-cdk-lib v2.278):

- `new HttpApi(this, 'Api', { apiName, description, createDefaultStage: false, defaultAuthorizer })` — when `authorizer` is set, `defaultAuthorizer = new HttpJwtAuthorizer('JwtAuthorizer', { jwtIssuer, jwtAudience })` from `aws-cdk-lib/aws-apigatewayv2-authorizers`. **This is the change-3 seam:** attaching Cognito auth is setting one property, not restructuring the stack (HLD Decision 5).
- Access logs: `new logs.LogGroup(this, 'AccessLogs', { retention: RetentionDays.TWO_WEEKS, removalPolicy: DESTROY })` + `new HttpStage(this, 'Stage', { httpApi: api, stageName: '$default', autoDeploy: true, accessLogSettings: { destination: new LogGroupLogDestination(logGroup), format: AccessLogFormat.jsonWithStandardFields() }, throttle })`. Verified: `HttpStageProps` supports `accessLogSettings`, `throttle`, `autoDeploy`, `stageName`; `LogGroupLogDestination` needs no extra IAM role for HTTP APIs.
- Default throttle when the prop is omitted: `rateLimit: 100, burstLimit: 50`. The baseline stack passes a tighter `{ rateLimit: 50, burstLimit: 100 }` — enough for a smoke test, small enough to bound abuse while the endpoint is unauthenticated.
- `Tags.of(this).add('component', component)` for clarity; the stack-level `component` tag is what the aspect checks.

**`GalaxyPythonFunction` construct** (`lib/constructs/galaxy-python-function.ts`, HLD question 1, part 2):

```ts
export interface GalaxyPythonFunctionProps {
  readonly component: string;
  readonly entry: string;                       // service dir: pyproject.toml + src/
  readonly handler: string;                     // e.g. 'galaxy_health.handler.handler'
  readonly description?: string;
  readonly environment?: Record<string, string>;
  readonly memorySize?: number;                 // default 256
  readonly timeout?: Duration;                  // default 30 s
  readonly forceDockerBundling?: boolean;       // default false; env GALAXY_DOCKER_BUNDLING=1 also forces
}
```

Implementation:

- `lambda.Function` with `runtime: Runtime.PYTHON_3_13` (verified: exists in aws-cdk-lib), `architecture: Architecture.ARM_64`, `removalPolicy: RemovalPolicy.DESTROY` (dev), `logGroup: new logs.LogGroup(..., { retention: RetentionDays.TWO_WEEKS, removalPolicy: DESTROY })` — the `logGroup` prop is the current recommended way to set retention (the `logRetention` prop is legacy), `memorySize: 256`, `timeout: Duration.seconds(30)`. No X-Ray active tracing in the baseline (HLD Security: execution role is CloudWatch-Logs-write only); Powertools tracing arrives with `galaxy_common` in change 2.
- **Bundling — uv local bundling with Docker fallback** (per the galaxy-aws-deploy skill). `code: Code.fromAsset(entry, { bundling: { image: Runtime.PYTHON_3_13.bundlingImage, command: <docker command>, local: <uv bundler> } })`. Verified API fact: `BundlingOptions.local` is an `ILocalBundling` whose `tryBundle(outputDir, options): boolean` runs *before* Docker bundling; returning `false` falls back to the Docker command.
  - `UvLocalBundling.tryBundle` (captures `entry` in a closure): (1) if `uv` is not on PATH → return `false` (Docker fallback); (2) `uv export --project <entry> --frozen --no-emit-project --no-hashes -o <tmp>/requirements.txt`; (3) `uv pip install --target <outputDir> --python-version 3.13 --python-platform aarch64-unknown-linux-gnu --only-binary :all: -r <tmp>/requirements.txt` — installs manylinux aarch64 wheels for the Lambda target regardless of host arch; (4) copy `<entry>/src/` into `outputDir`; (5) return `true`. Any failure → `false`. Both commands were verified to run on this machine (uv 0.x, CPython 3.13).
  - Docker fallback command (runs inside `Runtime.PYTHON_3_13.bundlingImage`, the SAM Python 3.13 build image): `bash -c 'pip install --quiet uv && uv export --project /asset-input --frozen --no-emit-project --no-hashes -o /tmp/req.txt && uv pip install --target /asset-output --python-version 3.13 --python-platform aarch64-unknown-linux-gnu --only-binary :all: -r /tmp/req.txt && cp -r /asset-input/src/. /asset-output/'`.
  - `--frozen` requires the committed root `uv.lock` to be current; a stale lock fails both paths and surfaces as a synth error — intentional (locks are part of the definition).
- **Alias strategy:** no alias in this change. The `live` qualified alias belongs to `GalaxyDurableFunction` (a later construct for durable executions, per AGENTS.md §8.3); `GalaxyPythonFunction` stays alias-free so it is not mistaken for a durable function.
- The construct sets `Tags.of(this).add('component', component)`; the stack applies the checked `component` tag.

**`BaselineStack` (`lib/baseline-stack.ts`):**

```ts
export class BaselineStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps) {
    super(scope, id, props);
    Tags.of(this).add('component', 'baseline');

    const fn = new GalaxyPythonFunction(this, 'HealthFunction', {
      component: 'baseline',
      entry: path.join(__dirname, '..', '..', '..', 'services', 'health'),
      handler: 'galaxy_health.handler.handler',
      description: 'Galaxy dev baseline health probe',
      environment: { BUILD_VERSION: buildVersion() },   // lib/build-version.ts
    });

    const api = new GalaxyHttpApi(this, 'HealthApi', {
      component: 'baseline',
      apiName: 'galaxy-dev-baseline',
      throttle: { rateLimit: 50, burstLimit: 100 },
    });
    api.api.addRoutes({
      path: '/health',
      methods: [HttpMethod.GET],
      integration: new HttpLambdaIntegration('HealthIntegration', fn),
    });

    new CfnOutput(this, 'HealthEndpointUrl', {
      value: `${api.api.apiEndpoint}/health`,
      description: 'Smoke-test target URL',
    });
  }
}
```

`HttpLambdaIntegration` (from `aws-cdk-lib/aws-apigatewayv2-integrations`) grants `lambda:InvokeFunction` to API Gateway automatically. The stack creates **only** these resources — component-group isolation (spec requirement) holds because the stack is the only thing the app instantiates.

**`buildVersion()` (`lib/build-version.ts`):** resolves `BUILD_VERSION` at synth time as `git describe --always --dirty` (short SHA, `-dirty` suffix on a dirty tree), falling back to `0.0.0-dev` when git is unavailable. This answers the HLD open question "version source": git SHA, because it identifies the deployed build precisely and needs no extra plumbing; it satisfies "non-empty string" and changes only when the definition changes, so re-deploy idempotency is unaffected.

**`infra/` project specifics** (HLD question 5):

- `cdk.json`: `{ "app": "npx tsx bin/galaxy.ts", "context": { "env": "dev" } }` — `tsx` as an infra devDependency; no compile step needed for synth.
- `tsconfig.json`: `strict: true`, `target: ES2022`, `module/moduleResolution: NodeNext`, `skipLibCheck: true`, `declaration`, `sourceMap` (standard CDK app template).
- `package.json` (`@galaxy/infra`, npm workspace member): scripts `build: tsc`, `typecheck: tsc --noEmit`, `lint: eslint src test --ext .ts`, `test: jest`, `synth: cdk synth --quiet`. devDependencies: `aws-cdk-lib ^2.278.0`, `constructs ^10.5.1`, `cdk-nag ^3.1.0`, `typescript ~5.9`, `tsx`, `@types/node`, `jest`, `ts-jest`, `@types/jest`, `eslint` + `typescript-eslint`.
- `cdk.context.json`: stays git-ignored (already in `.gitignore`). The baseline needs **no context lookups** (no VPC/AZ/AMI lookups), so synth works offline — a deliberate property of this minimal stack.
- `.gitignore`: existing entries already cover everything needed (`cdk.out/`, `infra/cdk-outputs*.json`, `cdk.context.json`, `node_modules/`, `.venv/`). No additions required; `uv.lock` **is** committed (it is part of the definition, required by `--frozen`).

### Handlers

**Health handler (`services/health/`)** — the first `services/` member and the uv workspace's proof-of-layout:

```text
services/health/
  pyproject.toml                 # name galaxy-health, requires-python >=3.13, no runtime deps
  src/galaxy_health/
    __init__.py
    handler.py
  tests/
    test_handler.py
```

`pyproject.toml`: `[project] name = "galaxy-health"`, `requires-python = ">=3.13"`, **no runtime dependencies** (stdlib only — `galaxy_common` does not exist until change 2, and the handoff forbids depending on it; no Powertools import here). Dev tooling (ruff, mypy, pytest) comes from the root workspace dev dependency-group. Build backend: `hatchling` with `packages = ["src/galaxy_health"]`.

**Handler contract** (matches `contracts/openapi/health.yaml`):

```python
def handler(event, context):
    try:
        _self_test()
        version = os.environ.get("BUILD_VERSION", "")
        if not version:
            raise HealthCheckError("BUILD_VERSION environment variable is missing")
        return {
            "statusCode": 200,
            "headers": {"content-type": "application/json"},
            "body": json.dumps({"status": "ok", "version": version}),
        }
    except HealthCheckError as exc:
        return {
            "statusCode": 500,
            "headers": {"content-type": "application/json"},
            "body": json.dumps({
                "code": "500",
                "reason": "InternalServerError",
                "message": str(exc),
                "status": "500",
            }),
        }
```

- **Self-test mechanism** (HLD question 4): the self-test is the two checks above — the forced-failure toggle and the `BUILD_VERSION` presence check. It runs inside the handler on every invocation; there is no separate health-check dependency (nothing external to probe yet).
- **Forced-failure toggle:** env var `HEALTH_FORCE_FAIL=true` makes `_self_test()` raise `HealthCheckError("forced self-test failure (HEALTH_FORCE_FAIL=true)")`. It is **set only in unit tests** (monkeypatched via `os.environ`); the stack never sets it, so the deployed endpoint cannot be made to fail by configuration. This is how the spec's failure scenario is testable without breaking production behavior (HLD Decision 6).
- **500 body:** TMF `Error` subset — `code` (`"500"`), `reason` (`"InternalServerError"`), `message`, `status` (`"500"`); `code` and `reason` are always non-empty (spec requirement). No secrets or PII ever appear in the body (the message is a fixed string or the missing-env-var notice).
- **`version` injection:** `BUILD_VERSION` env var, synth-time value from `buildVersion()` (git describe). Never hard-coded in code.
- Handler is pure stdlib (`json`, `os`), no I/O — cold start stays minimal (HLD NFR).

### Repo tooling (HLD question 3)

**Root `pyproject.toml` (uv workspace):**

```toml
[project]
name = "galaxy-workspace"
version = "0.0.0"
requires-python = ">=3.13"
dependencies = []

[tool.uv.workspace]
members = ["services/*", "agents/*", "simulators/*", "packages/py-common"]

[dependency-groups]
dev = ["ruff", "mypy", "pytest", "pytest-cov", "hypothesis"]
```

Verified: uv accepts member globs that match nothing (tested with `agents/*`, `simulators/*`, `packages/py-common` absent — `uv lock` and `uv sync` succeed), the root works as a virtual (non-packaged) root, and `uv run <tool>` from a member directory uses the shared workspace venv including the root dev group. `uv.lock` is committed. New `services/<component>/` folders become members automatically — no config change (spec auto-pickup requirement).

**Root `package.json` (npm workspaces + scripts):**

```json
{
  "workspaces": ["infra", "apps/*", "packages/ui-kit", "packages/api-clients"],
  "scripts": {
    "lint": "node scripts/workspace-tasks.mjs lint",
    "typecheck": "node scripts/workspace-tasks.mjs typecheck",
    "test": "node scripts/workspace-tasks.mjs test",
    "check": "npm run lint && npm run typecheck && npm run test",
    "infra:check": "npm run check && npm run synth --workspace @galaxy/infra",
    "smoke": "node scripts/smoke-test.mjs"
  }
}
```

`check` is the one-command repository tooling (spec requirement); `infra:check` is the compliance gate (check + `cdk synth`, which runs nag + both aspects). npm workspace globs that match nothing are tolerated, so `apps/*`, `packages/ui-kit`, `packages/api-clients` can stay absent until later changes create them.

**`scripts/workspace-tasks.mjs`** — Node ESM runner (Node ≥ 22, per root `engines`), chosen over shell for cross-platform determinism and structured failure reporting:

- **Discovery (auto-pickup):** Python workspaces = directories under `services/`, `agents/`, `simulators/`, `packages/` containing `pyproject.toml`; TS workspaces = `infra/`, `apps/*`, `packages/ui-kit`, `packages/api-clients` containing `package.json`. Discovered by `fs.readdirSync` scans — no glob dependency, no maintained list. **Marker skip rule:** a folder without the marker file is skipped (scaffolding in progress never breaks the run); a Python workspace without `tests/` skips only its test step.
- **Per-workspace commands:**
  - Python `lint`: `uv run ruff check .` then `uv run ruff format --check .` (cwd = workspace).
  - Python `typecheck`: `uv run mypy --strict src` (skipped with a note when no `src/`).
  - Python `test`: `uv run pytest -q` (skipped when no `tests/`).
  - TS `lint`/`typecheck`/`test`: `npm run <task> --if-present --workspace <name>` — each TS workspace defines its own scripts (`eslint`, `tsc --noEmit`, `vitest run`); `--if-present` skips workspaces that have not defined a task yet.
- **Aggregation:** runs *every* workspace for the requested task (no fail-fast), collects `{ workspace, task, exitCode, output }`, prints a summary that names each failing workspace and echoes the failing lines (pytest `FAILED`/`ERROR` lines, tsc errors, eslint errors), and exits 1 if any workspace failed (spec scenarios "Failing workspace is named" and "exits non-zero").

### Smoke test (HLD question 6)

**`scripts/smoke-test.mjs`** — Node ESM, plain `fetch` (no dependencies):

- **URL resolution:** first CLI argument if given; otherwise read `infra/cdk-outputs.dev.json` → `["Galaxy-dev-Baseline"]["HealthEndpointUrl"]`. Missing file/keys → clear error, exit 2.
- **Polling:** `GET` the URL every `SMOKE_POLL_INTERVAL_S` seconds (default **5**) until `SMOKE_TIMEOUT_S` seconds (default **120**) elapse. Success = HTTP 200 **and** JSON body `status === "ok"` **and** non-empty `version` (validates the contract, not just reachability).
- **Exit codes:** 0 on success; 1 on timeout — printing `health endpoint did not become healthy within <timeout>s` plus the last status seen (spec scenario "Smoke test fails on an unreachable endpoint"); 2 on usage/config errors.
- Answers the HLD open question: defaults 120 s / 5 s, env-overridable, no spec impact.

### Integration

None. No connectors, no system registry, no mappings, no callbacks, no simulators (proposal Impact). The single HTTP edge is Galaxy's own health endpoint.

### MCP and agents

None. No AgentCore Gateway exposure, no ADK agents, no model profiles (proposal Impact).

### UI

None. No routes, screens or components (proposal Impact).

### Security and IAM

- **Trust boundary:** public internet → API Gateway HTTP API → Lambda. No VPC, no data stores, no egress beyond AWS service endpoints.
- **Lambda execution role:** CDK-generated default role — inline policies only, scoped to the function's own log group (`logs:CreateLogStream`, `logs:PutLogEvents`, `logs:CreateLogGroup` on `/aws/lambda/<function>`). No AWS managed policies attached (keeps `AwsSolutions-IAM4`/`IAM5` clean), no wildcard permissions, no IAM users.
- **API Gateway → Lambda:** `lambda:InvokeFunction` granted by `HttpLambdaIntegration` to the API's execution principal only.
- **Access logs:** HTTP API access logs go to a dedicated log group (14-day retention); HTTP API writes them without an extra IAM role (verified: `LogGroupLogDestination` pattern).
- **Secrets:** none exist and none may be introduced; configuration is environment variables only.
- **Callback authentication:** N/A — no callbacks exist.
- **Flagged deviation for the security reviewer:** the endpoint is unauthenticated (recorded proposal assumption; deviation from AGENTS.md §8.6), mitigated by: no data, no side effects, no secrets/PII in request or response, `GET`-only (other methods rejected at the edge), stage throttle, and the `AwsSolutions-APIG4` suppression carrying the written reason. `add-identity-access` must revisit exposure (roadmap records this).

### Configuration

| Item | Kind | Value / source |
|---|---|---|
| `BUILD_VERSION` | Lambda env var | synth-time `git describe --always --dirty` (fallback `0.0.0-dev`) |
| `HEALTH_FORCE_FAIL` | Lambda env var | **test-only**; never set by the stack |
| `GALAXY_DOCKER_BUNDLING` | synth-time env var | `1` forces Docker bundling instead of uv local bundling |
| `SMOKE_TIMEOUT_S` / `SMOKE_POLL_INTERVAL_S` | smoke-test env vars | defaults 120 / 5 |
| `env` | CDK context | `dev` (set in `cdk.json`) |
| SSM parameters | — | none in this change |
| Feature flags | — | none in this change |

### Error model

| Surface | Failure | Behavior |
|---|---|---|
| `GET /health` | self-test failure (toggle or missing `BUILD_VERSION`) | HTTP 500, TMF `Error` subset body: non-empty `code`, `reason`, plus `message`, `status` |
| `GET /health` | stage throttle exceeded | HTTP 429 (API Gateway default body) |
| `GET /health` | any other method | rejected at the API Gateway edge (only `GET` route exists) |
| Synth | region confinement violation | synth fails, names stack path + offending region, **no resources created** |
| Synth | missing required tag | synth fails, names construct path + missing tag, **no resources created** |
| Synth | cdk-nag finding | synth fails, names rule id + construct path, **no resources created** |
| Smoke test | endpoint never answers 200-with-ok | exit 1 after timeout, message "did not become healthy" |
| Root tooling | any workspace fails | exit 1, summary names the failing workspace and failing test |

No downstream-system errors exist to map into TMF errors; the 500 body uses the TMF `Error` shape so the convention is established before `galaxy_common` formalizes it.

### Test design hooks

- **Handler unit tests** (`services/health/tests/test_handler.py`): success path (200, `status: ok`, non-empty `version`); forced-failure path (`HEALTH_FORCE_FAIL=true` → 500 with non-empty `code`/`reason`); missing-`BUILD_VERSION` path (500). Covers both spec health scenarios; the 500 path is unit-tested because the toggle is never deployed.
- **CDK assertion tests** (`infra/test/baseline-stack.test.ts`, `aws-cdk-lib` `Template.fromStack`): Lambda runtime `python3.13` + `arm64`; log retention 14 days; HTTP API stage has access logs + throttle; `GET /health` route with Lambda integration; stack tags `project=galaxy`, `env=dev`, `component=baseline`; `HealthEndpointUrl` output exists.
- **Aspect tests** (`infra/test/aspects.test.ts`): synth a test app with a stack pinned to `eu-west-1` → throws naming stack + region; synth a stack missing `component` → throws naming construct + tag; the real baseline synth passes both aspects.
- **Contract test:** Schemathesis against `contracts/openapi/health.yaml` for the 200 path (the 500 path is unreachable without the test-only toggle — documented, covered by unit tests instead).
- **Tooling auto-pickup test:** create a throwaway `services/<tmp>/` workspace with one passing test, run `npm run test`, assert it is executed and picked up with no config change (spec scenario), then remove it.
- **Smoke test:** the deploy gate itself (run after every deploy per the migration plan).
- Coverage: the handler and constructs are small; ≥ 80% line coverage on changed packages is reachable with the tests above.

### Resolved open questions

The HLD's six "For detailed design" questions and three open questions, answered:

1. **Construct APIs** → `GalaxyHttpApi` props above (optional `authorizer: { jwtIssuer, jwtAudience }` seam; `createDefaultStage: false` + explicit `HttpStage` with access logs/throttle); `GalaxyPythonFunction` props above (uv `tryBundle` local bundling with `aarch64-unknown-linux-gnu` wheels, Docker fallback via `Runtime.PYTHON_3_13.bundlingImage`, 14-day log retention via `logGroup`, **no alias** — the `live` alias belongs to the future `GalaxyDurableFunction` construct).
2. **Aspects + suppressions** → `RegionConfinementCheck` (Stack.region + `Token.isUnresolved`) and `RequiredTagsCheck` (merged stack+construct `TagManager.tagValues()`), both `IAspect`s that throw at synth; cdk-nag **v3** `Validations.of().acknowledge()` API; initial suppression list = exactly one entry (`AwsSolutions-APIG4`, written reason).
3. **Root scripts** → Node ESM `scripts/workspace-tasks.mjs`; per-workspace `uv run ruff/mypy/pytest` and `npm run <task> --if-present`; marker-file skip rule; aggregate-all-then-report failures.
4. **Health handler** → self-test = toggle + `BUILD_VERSION` presence; `HEALTH_FORCE_FAIL` test-only; 500 body = TMF Error subset (`code`/`reason` non-empty); `version` = synth-time `git describe --always --dirty`; contract hand-written at `contracts/openapi/health.yaml`.
5. **`infra/` specifics** → `cdk.json` app `npx tsx bin/galaxy.ts` + context `env=dev`; strict `tsconfig.json`; npm workspace `@galaxy/infra`; `cdk.context.json` git-ignored and not needed (no lookups); `.gitignore` already complete; `uv.lock` committed.
6. **Smoke test** → Node ESM `scripts/smoke-test.mjs`; URL argument overrides outputs-file reading; defaults 120 s timeout / 5 s interval, env-overridable; exit 0/1/2.

HLD open questions: version source → git describe (see 4); smoke timeout/interval → 120 s / 5 s (see 6); contract hand-written vs generated → hand-written (see 4).