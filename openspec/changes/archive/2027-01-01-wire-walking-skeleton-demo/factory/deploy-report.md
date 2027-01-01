# Deploy report: wire-walking-skeleton-demo

Status: **PASS** — dev released `5779f54c` (release exit 0, "Released 5779f54c to dev. Smoke test passed."), 29 stacks `UPDATE_COMPLETE`, outputs refreshed, shared smoke exit 0. Task 5.1 is complete.

Run: `09ea5605-a83b-4fcc-93d5-32fe38e80ad5` · attempt 1 · stage `deploy` · 2027-01-01
Release run: `16d312a7-f54c-4ff3-b035-d879bb7687ce` · attempt 1 (released `5779f54c` at 2027-01-01T09:32:40Z; last stack updated 2027-01-01T09:46:36Z)
Checkout: branch `change/wire-walking-skeleton-demo` · commit `5779f54c` · worktree `wire-walking-skeleton-demo` (1 commit ahead of `origin/main`, not pushed; the release path did not require a push)
Gates at entry: validationRun `189c06b8-4668-460f-8fb1-4f6fec870c32:1`; testRun `76e2644e-b374-456b-9258-6779c76c1c71:1`; implementation digest `cb4b43e54ef294bf623e72967d85f6b9ed2dc2aab90f6d396372309ac8aa89e9`; `factory/review-code.md` PASS (0 blocker, 0 major; advisory only); `factory/review-security.md` PASS (0 blocker, 0 major; 2 minor advisories).

**Attempt history.** Attempt 1 (run `9a56a2e2-4deb-42c0-a638-da10c984e525`) was **BLOCKED** at the release script's source safety check: `node scripts/release.mjs preview` and the single pre-approved `node scripts/release.mjs apply --target=dev` both exited **3** with `STOPPED` / `Commit these first, so the release can be traced: apps/studio/src/App.tsx, … and 14 more` (24 uncommitted product files; dev left unchanged, no deploy, no smoke). Resolution: the director committed the 24 product files plus the change records as `5779f54c`, restored the neutral prompts, and re-dispatched task 5.1. The release then ran successfully from that commit (run `16d312a7`). A third dispatch (run `09ea5605`, this report) re-verified the released state (still `5779f54c`), re-ran the shared smoke (exit 0) and the hosted Studio checks, and wrote this final report. `apply` was not re-run.

## 1. Preflight — PASS

- `aws sts get-caller-identity --profile aws-toolkit` → valid session (account `203407759531`, role `AccountFullAccessRole`); no `aws login` gate.
- `aws freetier get-account-plan-state --profile aws-toolkit` → `FREE` / `ACTIVE` (credits and expiry intact).
- `aws cloudformation describe-stacks --stack-name CDKToolkit --region us-east-2` → `CREATE_COMPLETE`; bootstrap exists.
- Shared release state (`.git/galaxy-dev-release.json`): previous dev release `44e9bafb` from `change/add-user-groups` at `2027-01-01T04:06:27Z`; that commit is contained in `5779f54c`, so the "dev runs a commit this branch does not contain" check does not fire.
- Branch relation: `origin/main` (`ac0f258c`) is an ancestor of HEAD `5779f54c` (0 behind, 1 ahead). No merge needed. No release lock present.

## 2. Plan — `node scripts/release.mjs preview --target=dev` → exit 0

The web apps built and `cdk synth` succeeded. Exit code **0**; output ended:

```text
No safety check would stop this release. Replacements are checked during apply.
```

Expected plan, confirmed by the director as the normal dev release effect: dev moves from `44e9bafb` to `5779f54c`, which is `ac0f258c` (13 merged commits since `44e9bafb`) plus this change's Studio bundle. 29 `Galaxy-dev-*` stacks were listed to release (`Galaxy-dev-Foundation` unchanged):

- The synthesized templates vs the live `44e9bafb` templates differed only in code, asset and description properties: 95 Lambda `Code` asset-key updates, 4 S3 web-asset zip updates (Studio + Portal), 1 `AWS::Lambda::Version` add/remove pair with the `PlanItemFunction` `live` alias (expected Lambda-version churn), and 19 description/in-place property updates (Secrets Manager / API Gateway v2 / alarm / scheduler descriptions, AppSync API key `Expires`, `HealthFunction` environment).
- No resource would be deleted, no resource carrying a standing charge would be added, and no stack was busy or missing.

## 3. Release — `node scripts/release.mjs apply --target=dev` → exit 0 (run once)

The single pre-approved command was run exactly once from the checkout root. Output ended with:

```text
Released 5779f54c to dev. Smoke test passed.
```

The release script created and executed each stack's change set; its safety check applied every change without a stop (the only add/remove pair was the churn-class `AWS::Lambda::Version` for `PlanItemFunction`, as expected); no stateful resource was deleted or replaced.

Stacks applied in dependency order (29 stacks; `Galaxy-dev-Foundation` unchanged):

| Stack | Changes applied |
|---|---|
| `Galaxy-dev-Baseline` | 4 |
| `Galaxy-dev-Identity` | 16 |
| `Galaxy-dev-ComponentIdentities` | 16 |
| `Galaxy-dev-IdentityAccess` | 35 |
| `Galaxy-dev-EventHub` | 23 |
| `Galaxy-dev-IntegrationHub` | 21 |
| `Galaxy-dev-ProductCatalog` | 18 |
| `Galaxy-dev-ServiceCatalog` | 18 |
| `Galaxy-dev-CpqSimulator` | 8 |
| `Galaxy-dev-OrderIntakeStub` | 5 |
| `Galaxy-dev-InventorySync` | 12 |
| `Galaxy-dev-ProductOrdering` | 16 |
| `Galaxy-dev-ServiceOrdering` | 12 |
| `Galaxy-dev-PartySimulator` | 7 |
| `Galaxy-dev-PartyAccount` | 11 |
| `Galaxy-dev-ProjectManagement` | 23 |
| `Galaxy-dev-PortalEvents` | 12 |
| `Galaxy-dev-ModelRegistry` | 7 |
| `Galaxy-dev-HubSeed` | 4 |
| `Galaxy-dev-BillingBridge` | 15 |
| `Galaxy-dev-IntegrationHubStub` | 6 |
| `Galaxy-dev-InventorySimulator` | 3 |
| `Galaxy-dev-NrmSimulator` | 3 |
| `Galaxy-dev-Orchestration` | 28 |
| `Galaxy-dev-EmailCaptureSimulator` | 3 |
| `Galaxy-dev-Notifications` | 23 |
| `Galaxy-dev-CosmosSimulator` | 10 |
| `Galaxy-dev-OsoSimulator` | 10 |
| `Galaxy-dev-WebHosting` | 10 |

- **Change-owned stack:** `Galaxy-dev-WebHosting` — new Studio and Portal asset zips (Studio bundle rebuilt with the dead-letter route, view, env/client wiring) and new `WebFirewallFunction` code; Studio and Portal URLs unchanged. The other 28 stacks carry the merged-but-unreleased `44e9bafb` → `5779f54c` code/description updates (no resource added or deleted for this change).
- **Outputs refreshed:** `infra/cdk-outputs.dev.json` (30 stacks).
- **Shared dev release state:** commit `5779f54c02b637e72c912bbed35c1cabcee9fc04`, branch `change/wire-walking-skeleton-demo`, at `2027-01-01T09:32:40Z` (re-checked in this run: still `5779f54c`).
- **Post-release stack health (re-checked in this run):** no `Galaxy-dev-*` stack is in a non-complete status — all 29 updated stacks are `UPDATE_COMPLETE`; `Galaxy-dev-Foundation` remains `CREATE_COMPLETE`.
- **Key outputs:** `StudioUrl = https://d3ilccxboutahx.cloudfront.net`; `PortalUrl = https://d1c89ifg7dyng9.cloudfront.net`; `HealthEndpointUrl = https://8f2fqw6wx6.execute-api.us-east-2.amazonaws.com/health`; `EventHubApiUrl = https://aewequ8r24.execute-api.us-east-2.amazonaws.com`; `IntegrationHub.ApiUrl = https://kqq901odkf.execute-api.us-east-2.amazonaws.com`; `Orchestration.ApiEndpoint = https://mcoxvpu404.execute-api.us-east-2.amazonaws.com`; `CosmosSimulator.ApiEndpoint = https://j42usp9y5j.execute-api.us-east-2.amazonaws.com`; `OsoSimulator.ApiEndpoint = https://bkng76xxui.execute-api.us-east-2.amazonaws.com`; `CpqSimulator.ApiEndpoint = https://tqwg6ahlk2.execute-api.us-east-2.amazonaws.com`.

## 4. Smoke — PASS

- Inside `apply`: the shared smoke ran and the release output ended `Smoke test passed.`
- Standalone `node scripts/smoke-test.mjs`: exit code **0**, all 27 checks ✓ — re-run twice (in the release run and again in this run) with the same result:
  - Health: `GET https://8f2fqw6wx6.execute-api.us-east-2.amazonaws.com/health` → HTTP 200, `status: "ok"`, opaque version `510fbf96938767de`.
  - Unauthenticated probes: event-hub, product-catalog and service-catalog → TMF 401 (`code=401 reason=MissingToken`).
  - Hosted apps: Studio and Portal deep links, security headers, scripts, sign-in settings, API passthrough (HTTP 401 without a token) and `web-origins` alignment all ✓.
  - Intake-routing and agreement checks: `kind=agreement` filter (2 entries), demo agreements seeded, mis-routed 12-site submission rejected (400 `IntakeRoutingRejected`), agreement-path submission completed (`intakePath=agreement`, `agreementReference agr-1`), CPQ simulator `targetUrl` restored to the OrderIntakeStub, hub `/invoke getAgreement(agr-1)` completed — all ✓.

## 5. Hosted Studio check — PASS; dead-letter notice expected

Re-checked in this run (read-only HTTP):
- `GET https://d3ilccxboutahx.cloudfront.net/` → **HTTP 200**; `GET https://d3ilccxboutahx.cloudfront.net/operations/dead-letter` → **HTTP 200** (SPA shell). (An HTTP client without a browser `User-Agent` gets HTTP 403 from the WAF; these checks use a browser `User-Agent`.)
- The hosted `index.html` references `/assets/index-ie61Hp3l.js` and `/assets/index-BLz-BNth.css`, exactly the `apps/studio/dist` build of this release — the new Studio bundle is live. The deployed JS asset (`/assets/index-ie61Hp3l.js`, HTTP 200) contains the dead-letter route and notice strings (`dead-letter-not-configured`, `The dead-letter view is not configured`, `/operations/dead-letter`, `/tmf-api/event/v4`).
- `GET https://d3ilccxboutahx.cloudfront.net/runtime-config.js` → **HTTP 200**; `window.__GALAXY_CONFIG__` carries the Cognito/OIDC values and the same-origin product-ordering and identity-access API bases, and **no `VITE_EVENT_HUB_API_BASE_URL`**.
- Therefore the hosted Studio's dead-letter view shows the **not-configured notice** (`The dead-letter view is not configured — set VITE_EVENT_HUB_API_BASE_URL for this app.`, `data-testid="dead-letter-not-configured"`) with **no list, no empty state, no redrive and no request**. This is **expected** until `assign-projects-through-user-groups` (consolidate row 33) forwards `/tmf-api/event/*` from CloudFront and sets the event-hub address to the **same origin** (`'/'`). No hosted proof of the list or redrive is claimed; the dead-letter walkthrough uses a locally run Studio through the Vite dev proxy.

## 6. Operator-gated checks — PENDING (none run; never marked passed without a run)

| Check | Exact command | Status |
|---|---|---|
| Live walking-skeleton demo run | `AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py` | **PENDING** — not run; expected exit 0 with every assertion held, ids and links printed, no secrets |
| Live demo, operator-confirmed dead-letter redrive | `AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py --hold-dead-letter --hold-timeout 120` (local Studio per `docs/runbooks/walking-skeleton-demo.md` §2d) | **PENDING** — not run |
| Leg 5 + `perf` capability-routing smoke (unchanged) | `AWS_PROFILE=aws-toolkit python3 scripts/smoke_capability_routing.py --legs 5,perf` | **PENDING** — not run; record leg 5 pass/fail and p50/p95/p99 per runbook §3 |
| Local Studio dead-letter walkthrough | `GALAXY_EVENT_HUB_PROXY_TARGET=https://aewequ8r24.execute-api.us-east-2.amazonaws.com VITE_EVENT_HUB_API_BASE_URL=/ npm run dev -w apps/studio` (127.0.0.1:5174, `/operations/dead-letter`) | **PENDING** — not run |

After an operator runs them, record the results (ids, states, links, leg-5 pass/fail, p50/p95/p99; never a token, password or secret) in the change's `factory/` records and in `docs/runbooks/walking-skeleton-demo.md` §5/§10.

## 7. Resources created and cost assessment — idle cost 0

- The change adds **no AWS resource**, no IAM change and no always-on or hourly-charged component; the release changed existing stack templates only (no new resource type, no deletion, no replacement). Idle cost **0**.
- Existing fixed charge: the WAF web ACL (≈ 8 USD/month, ADR-0048) is pre-owned and unchanged by this change. Demo runs pay only per-request/per-storage use of existing services.
- Not created by this deploy; created only if an operator runs the demo: the hub listener `sqs:walking-skeleton-demo` with its queue `galaxy-eventhub-walking-skeleton-demo` (4-day retention) and DLQ `galaxy-eventhub-walking-skeleton-demo-dlq` (14-day retention) via the delivered `POST /hub`; run-suffixed catalog artifacts (≤ 6 per run: active + draft spec, CFS, pattern, rule), the main order and the probe order/plan, and one redriven DLQ message copy (expires with the 4-day retention).
- No cleanup has been run yet; the dev resources are left in place for the human to keep or clean up (AGENTS.md §4.4).

## 8. Rollback

- No schema or data migration; no resource added. Rollback of the Studio change: revert the Studio change and redeploy the previous bundle through the same release path (`node scripts/release.mjs apply --target=dev`).
- Configuration the demo creates is data (integration-hub registry entries and mappings, catalog artifacts, CPQ template row, simulator config): simulator state clears with `POST /_sim/<sys>/reset`; the hub listener unregisters with `DELETE /tmf-api/event/v4/hub/{id}`; created catalog artifacts have no DELETE route and remain as run-suffixed demo data (cleanup / dev teardown per `docs/runbooks/deploy-dev.md` §5).

## 9. Cleanup commands (after the operator runs the live demo or the local Studio walkthrough)

From `docs/runbooks/walking-skeleton-demo.md` §6–§7; set the bases from `infra/cdk-outputs.dev.json` (`Galaxy-dev-IntegrationHub.ApiUrl` as `HUB_URL`, `Galaxy-dev-EventHub.EventHubApiUrl` as `EVENT_URL`, the simulator `ApiEndpoint` outputs as `COSMOS_URL` / `OSO_URL` / `CPQ_URL`). The operator supplies their own admin access token at run time; none is recorded here.

```bash
EVENT_BASE="$EVENT_URL/tmf-api/event/v4"

# 1. Simulator reset (restores seeded defaults; callbackUrl is preserved)
curl -s -X POST "$COSMOS_URL/_sim/cosmos/reset" -H "Authorization: Bearer $ADMIN_TOKEN"
curl -s -X POST "$OSO_URL/_sim/oso/reset" -H "Authorization: Bearer $ADMIN_TOKEN"
curl -s -X POST "$CPQ_URL/_sim/cpq/reset" -H "Authorization: Bearer $ADMIN_TOKEN"

# 2. Callback URL re-set to the hub receiver and read-back
curl -s -X PUT "$COSMOS_URL/_sim/cosmos/config" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d "{\"callbackUrl\": \"$HUB_URL/callbacks/cosmos\"}"
curl -s -X PUT "$OSO_URL/_sim/oso/config" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d "{\"callbackUrl\": \"$HUB_URL/callbacks/oso\"}"
curl -s "$COSMOS_URL/_sim/cosmos/config" -H "Authorization: Bearer $ADMIN_TOKEN"
curl -s "$OSO_URL/_sim/oso/config" -H "Authorization: Bearer $ADMIN_TOKEN"

# 3. Unregister the demo listener (id printed as listener=<id> by the demo run)
curl -s -X DELETE "$EVENT_BASE/hub/<listener-id>" -H "Authorization: Bearer $ADMIN_TOKEN"
```

Redrive a leftover seeded DLQ message with a fresh `Idempotency-Key` and no body:
`POST "$EVENT_BASE/deadLetter/<messageId>/redrive"`.

CPQ template restore (only after a killed run; set `:vid` / `:cid` to the recorded origin values, read from `GET <CpqSimulator ApiEndpoint>/_sim/cpq/templates/tpl-ott-dia-3site`):

```bash
aws dynamodb update-item \
  --table-name cpq-simulator-state \
  --key '{"pk": {"S": "TEMPLATE#tpl-ott-dia-3site"}, "sk": {"S": "TEMPLATE"}}' \
  --update-expression 'SET productOrder.productOrderItem[0].product.productSpecification.id = :vid, productOrder.relatedParty[0].partyOrPartyRole.id = :cid' \
  --expression-attribute-values '{"\":vid\": {\"S\": \"<origin spec id>\"}, \":cid\": {\"S\": \"<origin customer id>\"}}' \
  --profile aws-toolkit --region us-east-2
```

Dev teardown: `docs/runbooks/deploy-dev.md` §5 (rollback and per-stack teardown instructions). By AGENTS.md §4.4 dev teardown is decided and run by a person, not by a specialist: `node scripts/release.mjs teardown --target=dev` (interactive confirmation; separate teardown approval required). No teardown was requested or run.

## 10. Verification summary

| Check | Command / inspection | Result |
|---|---|---|
| Preflight | `aws sts get-caller-identity --profile aws-toolkit`; `aws freetier get-account-plan-state --profile aws-toolkit`; `aws cloudformation describe-stacks --stack-name CDKToolkit --region us-east-2` | PASS |
| Plan preview | `node scripts/release.mjs preview --target=dev` | PASS — exit 0, "No safety check would stop this release." |
| Release | `node scripts/release.mjs apply --target=dev` (run once) | PASS — exit 0, "Released 5779f54c to dev. Smoke test passed." |
| Shared smoke | `node scripts/smoke-test.mjs` (also run inside `apply`; re-run in this run) | PASS — exit 0, all 27 checks ✓ |
| Released state | `.git/galaxy-dev-release.json` commit `5779f54c`, branch `change/wire-walking-skeleton-demo`; `aws cloudformation describe-stacks` | PASS — 5779f54c, no unhealthy `Galaxy-dev-*` stack, outputs file holds 30 stacks |
| Hosted Studio loads | `GET https://d3ilccxboutahx.cloudfront.net/` and `/operations/dead-letter` | PASS — HTTP 200; new bundle live |
| Hosted Studio dead-letter notice | hosted `runtime-config.js` has no `VITE_EVENT_HUB_API_BASE_URL` | Expected — not-configured notice until row 33 |
| Operator-gated live checks | `scripts/demo-walking-skeleton.py`; `scripts/smoke_capability_routing.py --legs 5,perf`; local Studio walkthrough | PENDING — not run |

No secret, token or password is recorded in this report.
