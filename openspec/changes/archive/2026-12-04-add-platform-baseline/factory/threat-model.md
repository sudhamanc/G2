# Threat Model — add-platform-baseline

Reviewer: security-reviewer · Date: 2026-12-04 · Mode: threat-model
Inputs: `proposal.md`, `design.md` (HLD + LLD), `contracts/openapi/health.yaml`, `specs/platform-baseline/spec.md`, `docs/roadmap/platform-foundations.md`, AGENTS.md §7/§8.6.

## Verdict

**PASS** — with recorded mitigations and four minor findings (none blocking).

The one flagged deviation (unauthenticated `/health`, design Decision 9 / Security section) is **acceptable for this change**: the endpoint is a no-data, no-side-effect, GET-only liveness probe with a stage throttle, access logging, an explicit `AwsSolutions-APIG4` suppression carrying a written reason, and a recorded roadmap obligation for `add-identity-access` to revisit exposure. All required mitigations are present in the design. Findings TM-01…TM-04 are minor and listed for the build/review stages.

---

## 1. Assets and data classification

| Asset | Classification | Where it lives | Notes |
|---|---|---|---|
| Customer data | **None in this change** | — | No DSQL, DynamoDB, S3 (proposal Impact) |
| Order data | **None in this change** | — | No TMF resources |
| Credentials / model API keys | **None exist; none may be introduced** | — | Design Security: "Secrets: none exist and none may be introduced; configuration is environment variables only." AGENTS.md §8.5/§9 enforced |
| AWS account credentials (deploy-time) | Secret | Developer machine, `aws-toolkit` profile | Never enters the repo or deployed artifacts; deploys are human-approved (§4.4) |
| `BUILD_VERSION` (git describe SHA) | Public-class | Lambda env var, HTTP response | See TM-01 (minor information leakage) |
| Health response (`status`, `version`) | Public-class | HTTP response | Contract `HealthStatus` has `additionalProperties: false` — no field can be added by drift |
| CloudWatch logs (Lambda + API access logs) | Internal, low sensitivity | us-east-2, 14-day retention | Request metadata only; no PII, no secrets (no auth headers exist to leak) |
| `infra/cdk-outputs.dev.json` | Internal, low sensitivity | Local, git-ignored | Contains only the endpoint URL; no secrets (design Data model) |
| `uv.lock` / npm lockfiles | Integrity-critical | Repo, committed | `uv export --frozen` makes the lock part of the deployed definition — good supply-chain control |

## 2. Trust boundaries and entry points

| Boundary / entry point | Present? | Notes |
|---|---|---|
| Public internet → API Gateway HTTP API → Lambda (`GET /health`) | **Yes — the only external boundary** | Unauthenticated in this change (recorded assumption) |
| CPQ M2M / callback / webhook endpoints | No | No integrations, no callbacks in this change |
| Integration hub outbound calls / simulators | No | Out of scope (proposal) |
| Agents / MCP tools / AgentCore Gateway | No | No agents in this change |
| UIs (Project Portal, Studio) | No | No UIs in this change |
| Local repo → AWS (CDK synth/deploy) | Yes | Human-approved (`cdk deploy` permission prompt, §4.4); synth gates run before any resource exists |
| Smoke test → public endpoint | Yes | Local script, plain `fetch`, no credentials sent |
| Repo tooling → workspaces | Yes | Local execution of discovered workspace commands; governed by code review + committed locks |

## 3. STRIDE analysis

### 3.1 CDK app and synth-time gates (`infra/`)

| # | Threat (STRIDE) | Affected element | L / I | Required mitigation | Covered by design? |
|---|---|---|---|---|---|
| S1 | **Tampering** — infra definition edited to create out-of-region, untagged or non-compliant resources | `RegionConfinementCheck`, `RequiredTagsCheck`, cdk-nag | L / M | Fail synth before any resource exists; name offender | **Yes** — both aspects throw inside `visit()` during synth (design LLD, verified `Stack.isStack`, `Token.isUnresolved`, `TagManager` APIs); nag errors fail `cdk synth`; deploy only after clean synth |
| S2 | **Tampering** — an attacker (or mistake) removes/weakens the gates themselves | `bin/galaxy.ts`, `aspects.ts` | L / M | Code review + human deploy approval | **Yes (process)** — gates are code, so they are only as strong as review; §4.4 human approval on `cdk deploy` is the backstop. Acceptable for a showcase dev environment |
| S3 | **Information disclosure** — synth output or stack state leaks sensitive data | Templates, `cdk-outputs.dev.json` | L / L | No secrets in definition | **Yes** — no secrets exist; outputs file contains only the endpoint URL and is git-ignored |
| S4 | **Repudiation** — who deployed what | CloudFormation stack history | L / L | CloudFormation change sets / stack events | **Yes (AWS-native)** — CFN records the deployer; acceptable |
| S5 | **Denial of service** — gate failure blocks deploy | Synth gates | M / L | N/A | Not a security concern; gate failure is the intended behavior (fail closed) |

Note on S1 correctness: the region aspect rejects `undefined` and unresolved-token regions, which is the right failure mode (env-less stacks fail closed rather than passing). The tag aspect checks *effective* merged tags, matching how CloudFormation applies stack tags — no gap there.

### 3.2 Health API — the unauthenticated endpoint (flagged deviation)

| # | Threat (STRIDE) | Affected element | L / I | Required mitigation | Covered by design? |
|---|---|---|---|---|---|
| H1 | **Information disclosure** — public probe reveals platform existence and build identity | `GET /health` response | H / L | Minimize payload; no data, no internals | **Yes** — response is exactly `{status, version}`; `HealthStatus` is `additionalProperties: false`; contract documents `security: []` explicitly. Residual: `version` is a git SHA (TM-01, minor) |
| H2 | **Denial of service / cost abuse** — anonymous flood drives Lambda + API GW cost | HTTP API stage, Lambda | M / M | Rate limiting; bounded per-request cost | **Yes** — stage throttle `{rateLimit: 50, burstLimit: 100}` bounds worst-case invocation rate; Lambda is 256 MB, timeout 30 s, handler is pure stdlib (no I/O to amplify); account spend limit is the outer backstop (AWS guidance). Acceptable for dev |
| H3 | **Spoofing** — unauthenticated access to something it shouldn't reach | `/health` | H / L | Authn, or prove the endpoint is harmless | **Yes (by scope)** — no data, no side effects, no secrets, GET-only (other methods rejected at the edge since only a GET route exists); `AwsSolutions-APIG4` suppression carries a written reason; `add-identity-access` must revisit (roadmap + design seam: `GalaxyHttpApi.authorizer` prop). This is the recorded proposal assumption — **accepted** |
| H4 | **Tampering** — attacker modifies endpoint behavior | Handler, route | L / L | GET-only, no input processing | **Yes** — handler reads no request body, no query params, no headers; nothing attacker-controlled reaches code |
| H5 | **Repudiation** — abuse of the public endpoint untraceable | API access logs | L / L | Access logging | **Yes** — `HttpStage` access logs to a dedicated 14-day log group (`AwsSolutions-APIG1` remediated, not suppressed) |
| H6 | **Elevation of privilege** — public endpoint becomes a pivot | Lambda execution role | L / M | Least privilege | **Yes** — see 3.3 |

**Explicit assessment of the deferred-auth assumption (handoff question):** the exposure is acceptable for a no-data probe *because* the design bounds it on every axis: fixed minimal response schema, GET-only, no request parsing, stage throttle, access logs, no data stores, no egress, and a recorded, roadmap-tracked obligation to attach the Cognito JWT authorizer in `add-identity-access` (the `GalaxyHttpApi.authorizer` seam makes that a one-property change, so the deferral will not ossify). Rate limiting: present (stage throttle). Information leakage via version string: minor (TM-01).

### 3.3 Lambda handler and execution role

| # | Threat (STRIDE) | Affected element | L / I | Required mitigation | Covered by design? |
|---|---|---|---|---|---|
| L1 | **Elevation of privilege** — compromised handler reaches beyond its own logs | Execution role | L / M | Least-privilege role | **Yes** — CDK-generated default role: inline policies only, `logs:CreateLogStream`/`PutLogEvents`/`CreateLogGroup` scoped to the function's own log group; no managed policies, no wildcards, no IAM users; no VPC attachment; `lambda:InvokeFunction` granted only to the API Gateway principal via `HttpLambdaIntegration`. This is genuinely minimal |
| L2 | **Information disclosure** — secrets in logs or error bodies | Handler, logs | L / M | Never log/return secrets | **Yes** — no secrets exist; 500 body is a fixed string or the missing-env-var notice; contract states `message` "Never contains secrets or PII". `galaxy_common` logging (change 2) must keep this rule |
| L3 | **Denial of service via config** — `HEALTH_FORCE_FAIL` abused to make the deployed endpoint fail | `HEALTH_FORCE_FAIL` toggle | L / L | Toggle must be unreachable in deployed config | **Yes, with a regression-guard recommendation** — the stack never sets the var; only unit tests monkeypatch it. Residual risk is future drift (someone wires it through config later): add a CDK assertion that the deployed function's environment does **not** contain `HEALTH_FORCE_FAIL` (TM-02, minor). Note also: anyone with `lambda:UpdateFunctionConfiguration` could set it manually — that is an AWS-IAM concern, and the role model above shows no such principal exists beyond the deployer |
| L4 | **Tampering** — deployed code differs from repo | Bundling | L / M | Frozen lockfile, reproducible bundle | **Yes** — `uv export --frozen` fails synth on a stale lock (locks are part of the definition); Docker fallback uses the pinned `Runtime.PYTHON_3_13.bundlingImage`; `--only-binary :all:` prevents source-build surprises |
| L5 | **Information disclosure** — cold start / error verbosity | 500 responses | L / L | Fixed error strings | **Yes** — no stack traces or exception detail in the body |

### 3.4 Smoke-test script (`scripts/smoke-test.mjs`)

| # | Threat (STRIDE) | Affected element | L / I | Required mitigation | Covered by design? |
|---|---|---|---|---|---|
| T1 | **Tampering / SSRF-ish** — script directed at an arbitrary URL (malicious CLI arg or tampered outputs file) sends requests from the developer machine | URL resolution | L / L | Validate URL shape | **Partially** — the script runs locally with the developer's own privileges, so a tampered outputs file already implies local compromise; impact is limited to emitting a GET and reading the response. Still, cheap hardening: accept only `https://` URLs matching `*.execute-api.<region>.amazonaws.com` unless an explicit override flag is given (TM-03, minor). The script sends **no credentials and no headers**, so nothing leaks to a wrong host |
| T2 | **Spoofing (false green)** — a captive portal / proxy returns 200 with a wrong body, smoke test passes falsely | Success criteria | L / M | Validate the contract, not just reachability | **Yes** — success requires HTTP 200 **and** `status === "ok"` **and** non-empty `version`; a generic 200 fails the gate |
| T3 | **Information disclosure** — outputs file or URL committed to the repo | `cdk-outputs.dev.json` | L / L | Git-ignore | **Yes** — `.gitignore` already covers `infra/cdk-outputs*.json`; file contains no secrets regardless |
| T4 | **Denial of service** — runaway polling | Poll loop | L / L | Bounded timeout | **Yes** — default 120 s timeout, 5 s interval, env-overridable; exits 1 with a clear message |

### 3.5 Repo tooling (`workspace-tasks.mjs`, workspaces)

| # | Threat (STRIDE) | Affected element | L / I | Required mitigation | Covered by design? |
|---|---|---|---|---|---|
| R1 | **Tampering / supply chain** — malicious or vulnerable dependency enters a workspace | `uv.lock`, npm lockfiles | L / H | Frozen locks, audits | **Yes (process)** — `uv.lock` committed and `--frozen` enforced; §8.6 requires `npm audit --omit=dev` and `pip-audit` on every change — **must be run at the build/review stage of this change** (no lockfile-dependent findings can be pre-judged here) |
| R2 | **Tampering** — a planted folder with a `pyproject.toml`/`package.json` gets auto-discovered and its commands executed | Glob/readdir discovery | L / M | Code review of new folders | **Yes (process)** — discovery only picks up folders that exist in a reviewed commit; marker-file skip rule prevents scaffolding breakage but is not a security control, and does not need to be |
| R3 | **Information disclosure** — tool output echoes secrets | Aggregated failure output | L / L | No secrets in repo | **Yes** — no secrets exist; output echoes test/lint failures only |

## 4. Galaxy-specific checks (AGENTS.md §8.6)

| Check | Applicable? | Result |
|---|---|---|
| SSRF via registry URLs (allowlist; block private/link-local/metadata) | No | No outbound calls exist in this change. The only client is the local smoke-test script (T1 above) |
| Callback spoofing (HMAC/OAuth, replay protection) | No | No callbacks exist |
| IDOR (PM sees only assigned customers via Verified Permissions) | No | No data, no users; arrives with `add-identity-access` |
| Prompt injection via tool outputs / documents; agent tool overreach | No | No agents, no MCP tools |
| Secrets in durable step results, logs or events | No (guarded) | No durable executions, no events, no secrets. Rule recorded for `galaxy_common` (change 2) and all later handlers |
| Mass assignment in TMF PATCH | No | No PATCH, no TMF resources |
| DLQ replay safety (idempotency) | No | No queues; event hub arrives with `add-event-hub` |
| Every API authenticated (§8.6) | **Yes — deviation** | `/health` unauthenticated: recorded proposal assumption, scoped to a no-data probe, throttled, logged, suppression with written reason, revisit recorded in `add-identity-access`. **Accepted with conditions below** |
| cdk-nag clean | Yes | Expected exactly one suppression (`AwsSolutions-APIG4`) with written reason; all others remediated (APIG1 via access logs). Verify at code review that the suppression list stays at one entry |
| Dependency audits (§8.6) | Yes | Must run `npm audit --omit=dev` (infra workspace) and `uvx pip-audit` at the build/review stage — carried as a build-stage requirement, not a design gap |

## 5. Findings

| ID | Severity | Area | Finding | Fix guidance | Owner |
|---|---|---|---|---|---|
| TM-01 | minor | Information disclosure | `version` exposes the git describe SHA (and the `-dirty` suffix reveals tree state) on a public unauthenticated endpoint. Low impact for a dev showcase, but it is a real (if small) fingerprint and will persist into any future environment that keeps the endpoint public | Keep as-is for dev; when `add-identity-access` revisits exposure, prefer a non-revealing build identifier (e.g. opaque build id or date) if the endpoint remains public anywhere | technical-designer (note for change 3) |
| TM-02 | minor | Config drift guard | `HEALTH_FORCE_FAIL` is test-only by convention ("the stack never sets it"), but nothing machine-checks that. A later change could wire it through config and silently make the deployed endpoint fail | Add a CDK assertion in `infra/test/baseline-stack.test.ts`: the deployed `HealthFunction` environment must **not** contain `HEALTH_FORCE_FAIL` (and must contain a non-empty `BUILD_VERSION`) | technical-designer (design already implies it; make it a test) |
| TM-03 | minor | Smoke-test URL handling | The script fetches whatever URL the CLI arg or outputs file provides, with no scheme/host validation | Restrict to `https://` + `*.execute-api.us-east-2.amazonaws.com` by default; require an explicit `--allow-url` style override for anything else | technical-designer |
| TM-04 | minor | Cost abuse ceiling | Stage throttle (50 rps / 100 burst) bounds per-stage rate, but HTTP API also has account-level default limits; sustained abuse still bills Lambda invocations until throttled | Acceptable for dev (spend limit is the outer backstop). No action now; if the endpoint ever stays public beyond dev, add WAF or auth | none (recorded) |

No blocker or major findings.

## 6. Conditions attached to the PASS

1. The single `AwsSolutions-APIG4` suppression must keep its written reason and must not grow without review (design already states this).
2. `add-identity-access` (change 3) **must** revisit the `/health` exposure — recorded in the roadmap and in the design's Security section; the `GalaxyHttpApi.authorizer` seam exists so this is a small change.
3. Dependency audits (`npm audit --omit=dev`, `uvx pip-audit`) run at the build/review stage per §8.6.
4. At code review, verify: execution role is logs-only inline policies; no secrets anywhere (`git grep` per §8.6 review checklist); access logs and throttle present in the synthesized template; TM-02 assertion present.

---

```handoff
status: PASS
change: add-platform-baseline
stage: threat-model
agent: security-reviewer
summary: STRIDE threat model of the CDK dev-baseline design is complete and the verdict is PASS. The unauthenticated /health endpoint is acceptable as a recorded, bounded deviation (no data, no side effects, GET-only, stage throttle 50/100, access logs, written APIG4 suppression, revisit committed in add-identity-access); HEALTH_FORCE_FAIL is test-only by construction with a recommended regression assertion; the Lambda execution role is genuinely least-privilege (logs-only, scoped to its own log group); synth-time gates fail closed before any resource exists. Four minor findings recorded (version-string fingerprint, force-fail drift guard, smoke-test URL validation, cost-abuse ceiling); none blocking.
artifacts:
  - openspec/changes/add-platform-baseline/factory/threat-model.md
issues:
  - id: threat-model-1
    severity: minor
    owner: technical-designer
    detail: TM-01 — version exposes git SHA (and -dirty state) on a public endpoint; keep for dev, prefer opaque build id if the endpoint stays public in change 3.
  - id: threat-model-2
    severity: minor
    owner: technical-designer
    detail: TM-02 — add a CDK test asserting the deployed Lambda environment never contains HEALTH_FORCE_FAIL and always has non-empty BUILD_VERSION.
  - id: threat-model-3
    severity: minor
    owner: technical-designer
    detail: TM-03 — smoke-test script should validate the URL is https and matches *.execute-api.us-east-2.amazonaws.com unless explicitly overridden.
  - id: threat-model-4
    severity: minor
    owner: none
    detail: TM-04 — recorded cost-abuse ceiling (stage throttle + account spend limit); no action for dev; revisit if the endpoint stays public beyond dev.
questions: []
next: factory
```