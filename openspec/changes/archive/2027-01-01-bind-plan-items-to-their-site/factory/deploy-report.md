# Deploy report: bind-plan-items-to-their-site

Status: **PASS** — released to `dev` and the shared smoke test passed. The single pre-approved release
`node scripts/release.mjs apply --target=dev` exited **0**; the released commit is `9102778c`
(`9102778c04414fbc2d713e6028f7c9c1f903cf5e`) on branch `change/bind-plan-items-to-their-site`.

Run: `fd976ab1-8ff3-4c65-903d-cd57994408a7` · attempt 1 · stage `deploy` · 2027-01-01
Checkout: branch `change/bind-plan-items-to-their-site` · HEAD `9102778c` · worktree `bind-plan-items-to-their-site`
Gates at entry: validationRun `35c5034b-18cc-4958-bca4-9a148cb5fafd:1`; testRun `cd78eccf-c915-400f-a4ec-f816d80360f7:1`;
`factory/review-code.md` PASS; `factory/review-security.md` PASS.

## 1. Preflight — OK

- AWS profile `aws-toolkit`, region `us-east-2`, account `203407759531`; `aws sts get-caller-identity` exit 0.
- Free-tier plan: `FREE` / `ACTIVE` (`aws freetier get-account-plan-state --profile aws-toolkit --region us-east-2`).
- CDK bootstrap present: `aws cloudformation describe-stacks --stack-name CDKToolkit --profile aws-toolkit --region us-east-2` → `CREATE_COMPLETE`.
- Source checks inside the release: product tree clean (only `.opencode/agents/` and `.opencode/board/` differ, excluded by `dirtyFiles`); `origin/main` `11353c24` is contained in HEAD; installed packages match `package-lock.json`; shared dev state runs a commit this branch contains.

## 2. Plan — `node scripts/release.mjs preview --target=dev` → exit 0

- Output: `No safety check would stop this release. Replacements are checked during apply.`
- 29 stacks listed to release (all `Galaxy-dev-*` stacks). A template-level comparison (`npx cdk diff` against the
  live templates, read-only) shows every difference is an in-place `Modify`:
  - Lambda `Code.S3Key` asset-hash updates on the functions in each stack (the orchestration change in
    `services/orchestration` and the simulator/demo fixes carried by the branch);
  - Lambda/template Description text where the live template holds a mangled character (`?`) instead of the
    source UTF-8 dash/arrow character (Outputs, Secrets, API, Alarm, Schedule and Lambda descriptions — text only);
  - the `PortalEvents` AppSync publish API key `Expires` value (time-based key rotation);
  - `Galaxy-dev-Orchestration`: `PlanItemFunction` code update, a new `AWS::Lambda::Version` and the `live` alias
    FunctionVersion roll (version churn only), plus the other orchestration function code updates.
- No stack added, no stack removed; no resource added or removed other than the `AWS::Lambda::Version` roll
  (CHURN); no resource replacement; no standing charge; no conditional replacement on a stateful resource.
- The expected change itself (orchestration service rebuild, simulator settings fix `6c858055`, demo registration
  fix already on main) is included; `infra/` in the checkout has no diff from the base.

## 3. Release — `node scripts/release.mjs apply --target=dev` → exit 0, run once

- Released `9102778c` to dev; shared release state `<git-common-dir>/galaxy-dev-release.json` now records
  `commit 9102778c…` from `change/bind-plan-items-to-their-site` at `2027-01-01T19:26:34Z` with all 29 stacks.
- All 29 stacks updated in place: Baseline, Identity, ComponentIdentities, IdentityAccess, EventHub,
  IntegrationHub, ProductCatalog, ServiceCatalog, CpqSimulator, OrderIntakeStub, InventorySync, ProductOrdering,
  ServiceOrdering, PartySimulator, PartyAccount, ProjectManagement, PortalEvents, ModelRegistry, HubSeed,
  BillingBridge, IntegrationHubStub, InventorySimulator, NrmSimulator, Orchestration, EmailCaptureSimulator,
  Notifications, CosmosSimulator, OsoSimulator, WebHosting.
- Per-stack change counts reported by `apply`: 3–28 changes per stack, applied without a stop; no `STOPPED`
  message and no rollback.
- The `Modifying an existing lambda to use durability … (Construct Annotations)` INFO line is a CDK construct
  annotation for `Galaxy-dev-Orchestration/PlanItemFunction`; the change set for `PlanItemFunction` is a
  `Code` update plus a new published version and alias roll, not a replacement.

## 4. Smoke — PASS

- The shared smoke inside `apply` passed (`smoke test: all add-intake-routing-and-agreement checks passed`),
  and `node scripts/smoke-test.mjs` was run again after the release: **exit 0**, all checks green.
- Health: `HTTP 200`, `status "ok"`, opaque version `b7519b73a5a449a1`.
- Unauthenticated TMF probes answer `401` (`MissingToken`) for event-hub, product-catalog and service-catalog.
- Studio and Portal serve the app at a deep link, send their security headers, serve their script, expose
  sign-in settings, pass API calls through (HTTP 401 without a token), and their addresses match
  `STUDIO_ORIGIN` / `PORTAL_ORIGIN` in `infra/lib/web-origins.ts`.
- Intake routing/agreement checks: `kind=agreement` filter returns `agreement-system` (2 entries); simulator
  `targetUrl` pointed at ProductOrdering and restored to OrderIntakeStub; demo agreements seeded (`agr-1` active,
  `agr-2` suspended, `agr-3` cust-1); mis-routed 12-site submission rejected 400 `IntakeRoutingRejected`; agreement
  path completed with `intakePath=agreement` + `agreementReference agr-1`; hub `/invoke getAgreement(agr-1)`
  completed with the TMF651 agreement.
- No failure was seen in any smoke step.

## 5. Endpoints and URLs (refreshed outputs, `infra/cdk-outputs.dev.json`, 30 stacks)

- Orchestration API: `https://mcoxvpu404.execute-api.us-east-2.amazonaws.com`
- Plan-item function ARN: `arn:aws:lambda:us-east-2:203407759531:function:galaxy-dev-orchestration-plan-item`
- Orchestration delivery queues: `https://sqs.us-east-2.amazonaws.com/203407759531/galaxy-eventhub-orchestration-so`,
  `…-orchestration-po`, `…-orchestration-self`
- Baseline health: `https://8f2fqw6wx6.execute-api.us-east-2.amazonaws.com/health`
- Studio: `https://d3ilccxboutahx.cloudfront.net` · Portal: `https://d1c89ifg7dyng9.cloudfront.net`
- Web ACL (pre-existing, us-east-1 CloudFront exception): `arn:aws:wafv2:us-east-1:203407759531:global/webacl/galaxy-dev-web/2e77c8b7-4195-400f-b5c8-c4055f6aca66`

## 6. Resources created, cost assessment

- **No new AWS resource, table, bucket, queue, schedule, IAM role/policy, Cedar policy, secret value or parameter
  was created by this change.** All stack changes are in-place updates (function code/version, description text,
  API key expiry).
- **No DDL, migration or index** (`git diff 8e2f56b6 -- services/orchestration/migrations` empty).
- **Generated API client unchanged** (`git diff 8e2f56b6 -- packages/api-clients/src/generated` empty).
- **Idle cost 0:** no always-on or hourly-charge resource was added. The only standing charge is the pre-owned
  CloudFront/WAF web ACL (≈ 8 USD/month, ADR-0048), unchanged by this release. The existing per-minute
  notifications outbox-recovery schedule was already provisioned; only its Description text changed.
- `verification: V-12` — `git diff 8e2f56b6 -- infra` is empty (0 lines): no IAM, Cedar, secret, queue or schedule
  change in the change itself; no synth/`cdk-nag` delta in the change.

## 7. Operator-gated checks — PENDING (none run; never marked passed without a run)

| Check | Exact command | Status |
|---|---|---|
| Live walking-skeleton demo | `AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py` | **PENDING** — not run at the deploy stage; the human runs it after the merge (director instruction). Expected exit 0: the Act 3 plan check asserts plan state, 12 items carrying `site-a`/`site-b`/`site-c` (4 per site), pattern id and version 1, and job states in the item-state vocabulary; Cosmos and OSO accept the work with their `siteRef`; the scripted site failure is recovered from the fallout queue; the order `completed` |
| Leg 5 + `perf` capability-routing smoke (unchanged, inherited budgets) | `AWS_PROFILE=aws-toolkit python3 scripts/smoke_capability_routing.py --legs 5,perf` | **PENDING** — not run; record leg 5 pass/fail and p50/p95/p99 per `docs/runbooks/walking-skeleton-demo.md` §3 after an operator run |
| Pattern dry run with a one-site sample (unchanged preview) | `POST /tmf-api/serviceCatalogManagement/v5/fulfillmentPattern/{id}/dryRun` with a one-site sample (see `docs/demo/bind-plan-items-to-their-site.md` Beat 5) | **PENDING** — not run; expected `siteId: null` on every non-fan-out preview item |

No task checkbox is ticked by this report; the director updates `tasks.md`.

## 8. Rollback and cleanup

- **Rollback:** CloudFormation applies each release as an in-place update and rolls back automatically on a
  failed stack update. Rolling back this release is redeploying the previous orchestration build (dev previously
  ran `5779f54c` from `change/wire-walking-skeleton-demo`) through the normal release path after re-verification.
  Plan items written under the new rule keep their `site_id` values as data; no schema is reversed (design ›
  Migration Plan step 3). No rollback was needed.
- **Resources created: none.** Nothing is provisioned by this change, so the keep/cleanup decision on the
  existing dev resources is the human's (AGENTS.md §4.4). Teardown reference: `docs/runbooks/deploy-dev.md` §5;
  full dev teardown is `node scripts/release.mjs teardown --target=dev`, which is interactive, needs a person's
  separate approval, and was **not** requested or run.
- **Demo artifacts:** run-suffixed demo artifacts are cleaned per the cleanup commands in
  `docs/runbooks/walking-skeleton-demo.md` after an operator runs the demo.

## 9. Verification summary

| Check | Command / inspection | Result |
|---|---|---|
| Preflight | `aws sts get-caller-identity --profile aws-toolkit`; `aws freetier get-account-plan-state --profile aws-toolkit --region us-east-2`; `aws cloudformation describe-stacks --stack-name CDKToolkit --profile aws-toolkit --region us-east-2` | PASS — identity, FREE/ACTIVE, CREATE_COMPLETE |
| Plan preview | `node scripts/release.mjs preview --target=dev` | PASS — exit 0, `No safety check would stop this release`, 29 stacks in-place only |
| Plan detail | `npx cdk diff --app infra/cdk.out/release-preview --profile aws-toolkit --strict` | PASS — read-only; only `Modify` changes and the Lambda version CHURN roll; no add/remove/replace |
| Release | `node scripts/release.mjs apply --target=dev` | PASS — exit 0, run once; `Released 9102778c to dev. Smoke test passed.` |
| Shared smoke | `node scripts/smoke-test.mjs` | PASS — exit 0, all checks green |
| Infra / migrations / generated client diff | `git diff 8e2f56b6 -- infra`; `git diff 8e2f56b6 -- services/orchestration/migrations`; `git diff 8e2f56b6 -- packages/api-clients/src/generated` | PASS — all empty (V-12; idle cost 0) |
| Operator-gated live checks | `scripts/demo-walking-skeleton.py`; `scripts/smoke_capability_routing.py --legs 5,perf`; pattern dry run | PENDING — not run at this stage |

No secret, token or password is recorded in this report.
