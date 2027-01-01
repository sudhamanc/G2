# Deploy report: wire-walking-skeleton-demo

Status: **BLOCKED — not deployed.** Task 5.1's single pre-approved dev release command (`node scripts/release.mjs apply --target=dev`) exited **3** at the release script's source safety check because the checkout has uncommitted product files. Dev was left unchanged; the release did not build a change set, did not deploy and the smoke test was not run. The director must commit the implementation files and re-dispatch task 5.1.

Run: `9a56a2e2-4deb-42c0-a638-da10c984e525` · attempt 1 · stage `deploy` · 2027-01-01
Checkout: branch `change/wire-walking-skeleton-demo` · HEAD `ac0f258c` · worktree `wire-walking-skeleton-demo`
Gates at entry: validationRun `189c06b8-4668-460f-8fb1-4f6fec870c32:1`; testRun `76e2644e-b374-456b-9258-6779c76c1c71:1`; implementation digest `cb4b43e54ef294bf623e72967d85f6b9ed2dc2aab90f6d396372309ac8aa89e9`; `factory/review-code.md` PASS (0 blocker, 0 major; advisory only); `factory/review-security.md` PASS (0 blocker, 0 major; 2 minor advisories).

## 1. Preflight — PASS

- `aws sts get-caller-identity --profile aws-toolkit` → valid session (account `203407759531`, role `AccountFullAccessRole`); no expired credentials, so no `aws login` gate.
- `aws freetier get-account-plan-state --profile aws-toolkit` → `FREE` / `ACTIVE` (remaining credits and expiry intact).
- `aws cloudformation describe-stacks --stack-name CDKToolkit --region us-east-2` → `CREATE_COMPLETE`; bootstrap exists.
- Shared release state (`.git/galaxy-dev-release.json`): last dev release `44e9bafb` from branch `change/add-user-groups` at `2027-01-01T04:06:27Z`. That commit is contained in this checkout's HEAD, so the "dev runs a commit this branch does not contain" check does not fire.
- Branch relation: `HEAD` == `origin/main` == `ac0f258c`; the branch contains `origin/main` (0 commits behind). No merge is needed.
- No release lock present; the apply run acquired and released the lock normally.

## 2. Plan preview — `node scripts/release.mjs preview --target=dev`

Command run from the checkout root (read-only); the web apps built and `cdk synth` succeeded. Exit code **3** — the script stopped at the source safety check, before it could print "No safety check would stop this release".

Exact stop output:

```text
STOPPED
Commit these first, so the release can be traced: apps/studio/src/App.tsx, apps/studio/src/lib/api/clients.tsx, apps/studio/src/lib/auth/config.ts, apps/studio/src/lib/roles.ts, apps/studio/src/router.tsx, apps/studio/src/routes/RootLayout.tsx, apps/studio/src/test/helpers.tsx, apps/studio/src/test/orderOperationsSecurity.test.tsx, apps/studio/src/test/runtimeConfig.test.ts, apps/studio/src/test/studioShell.test.tsx and 14 more
```

What the comparison showed before the stop:

- `Stacks to release:` **all 29 `Galaxy-dev-*` stacks** — not the Studio bundle alone. Cause: live dev is at `44e9bafb` (last release) and this checkout is at `ac0f258c`, 13 merged commits later (`c875ffe4` perf/build changes, `e67c817c` observability, `e0daedda` release check, `02d68843` smoke/docs, and the roadmap/merge commits). Comparison of the synthesized templates with the live templates found only code, asset and in-place/description differences: 95 Lambda `Code` asset-key updates, 4 S3 web-asset zip updates (Studio + Portal), 1 `AWS::Lambda::Version` add/remove pair with its `live` alias (churn class), and 19 description/in-place updates (Secrets Manager / API Gateway v2 / alarm / scheduler descriptions, AppSync API key `Expires`, `HealthFunction` environment).
- No stack was busy or missing; no resource would be deleted (no removed non-churn resource); no resource carrying a standing charge would be added. The stop output listed **only** the uncommitted-files problem.
- Resource replacements are evaluated during `apply` by the change-set safety check; `apply` stopped before that step, so this report does not claim change sets were reviewed. The diff observed above changed no resource type.
- Preview wrote only git-ignored build output (`apps/*/dist`, `infra/cdk.out/release-preview`); no tracked file changed.

The 24 uncommitted product files the check refuses on (records under `openspec/`, `docs/`, `.opencode/board/`, `.opencode/agents/` are excluded from the check):

| # | File | State |
|---|---|---|
| 1 | `apps/studio/src/App.tsx` | modified |
| 2 | `apps/studio/src/lib/api/clients.tsx` | modified |
| 3 | `apps/studio/src/lib/auth/config.ts` | modified |
| 4 | `apps/studio/src/lib/roles.ts` | modified |
| 5 | `apps/studio/src/router.tsx` | modified |
| 6 | `apps/studio/src/routes/RootLayout.tsx` | modified |
| 7 | `apps/studio/src/test/helpers.tsx` | modified |
| 8 | `apps/studio/src/test/orderOperationsSecurity.test.tsx` | modified |
| 9 | `apps/studio/src/test/runtimeConfig.test.ts` | modified |
| 10 | `apps/studio/src/test/studioShell.test.tsx` | modified |
| 11 | `apps/studio/vite.config.ts` | modified |
| 12 | `apps/studio/src/features/order-operations/DeadLetterScreen.tsx` | new |
| 13 | `apps/studio/src/features/order-operations/deadLetterFormat.ts` | new |
| 14 | `apps/studio/src/features/order-operations/deadLetterQueries.ts` | new |
| 15 | `apps/studio/src/test/deadLetterProxy.test.ts` | new |
| 16 | `apps/studio/src/test/deadLetterQueries.test.tsx` | new |
| 17 | `apps/studio/src/test/deadLetterScreen.test.tsx` | new |
| 18 | `apps/studio/vite.proxy.ts` | new |
| 19 | `scripts/demo-walking-skeleton.py` | new |
| 20 | `tests/conftest.py` | new |
| 21 | `tests/contract/test_walking_skeleton_demo.py` | new |
| 22 | `tests/e2e/walking-skeleton-demo.spec.ts` | new |
| 23 | `tests/integration/test_walking_skeleton_demo.py` | new |
| 24 | `tests/security/test_walking_skeleton_demo.py` | new |

Also untracked but outside the release dirty check: the whole `openspec/changes/wire-walking-skeleton-demo/` directory (proposal, specs, design, tasks, factory records including this report) and the two docs files (`docs/demo/wire-walking-skeleton-demo.md`, `docs/runbooks/walking-skeleton-demo.md`). Factory-generated `.opencode/agents/*.md` are modified in the working tree (excluded from the release check; director's to handle).

## 3. Release apply — `node scripts/release.mjs apply --target=dev`

Run **once**, exactly as the pre-approved command, from the checkout root. Exit code **3**.

Exact output:

```text
STOPPED
Commit these first, so the release can be traced: apps/studio/src/App.tsx, apps/studio/src/lib/api/clients.tsx, apps/studio/src/lib/auth/config.ts, apps/studio/src/lib/roles.ts, apps/studio/src/router.tsx, apps/studio/src/routes/RootLayout.tsx, apps/studio/src/test/helpers.tsx, apps/studio/src/test/orderOperationsSecurity.test.tsx, apps/studio/src/test/runtimeConfig.test.ts, apps/studio/src/test/studioShell.test.tsx and 14 more
```

(Exact message as printed; the stop line names the 24 files listed in §2, truncated by the script to the first 10 plus "and 14 more".)

Result: **nothing deployed.** The stop happened at `checkSource()` before any change set, stack update, output refresh or smoke test. Dev is unchanged (last release remains `44e9bafb`). No workaround or retry was attempted.

## 4. Smoke, hosted Studio and the expected dead-letter notice

- `node scripts/smoke-test.mjs`: **NOT RUN** — there was no release to smoke. Run it after a successful apply (the release script also runs it as part of `apply`).
- Hosted Studio HTTP check (read-only, against the **current** hosted bundle = previous release, since this change's bundle was not published):
  - `GET https://d3ilccxboutahx.cloudfront.net/` → **HTTP 200**, `<title>Galaxy Studio</title>`;
  - `GET https://d3ilccxboutahx.cloudfront.net/operations/dead-letter` → **HTTP 200** (SPA shell).
  - Note: an HTTP client without a browser `User-Agent` gets HTTP 403 from the WAF; the 200s above are with a browser `User-Agent` (and the page text `Galaxy Studio`).
- Hosted Studio dead-letter notice — **expected after this change releases** (SV-5): the hosted Studio sets no event-hub address and CloudFront does not forward `/tmf-api/event/*`, so `/operations/dead-letter` renders the not-configured notice
  `The dead-letter view is not configured — set VITE_EVENT_HUB_API_BASE_URL for this app.` (`data-testid="dead-letter-not-configured"`) with no list, no empty state, no redrive and no request — until `assign-projects-through-user-groups` (consolidate row 33) forwards `/tmf-api/event/*` and sets its event-hub address to the **same origin** (`'/'`). The demo uses a locally run Studio through the Vite dev proxy. Until the release runs, the hosted bundle is still the previous release's bundle and does not contain this route.

## 5. Operator-gated checks — all PENDING (never marked passed without a run)

| Check | Exact command | Status |
|---|---|---|
| Live walking-skeleton demo run | `AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py` | **PENDING** — not run by an operator; expected exit 0, every assertion held, ids and links printed, no secrets |
| Live demo, operator-confirmed dead-letter redrive | `AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py --hold-dead-letter --hold-timeout 120` (local Studio per `docs/runbooks/walking-skeleton-demo.md` §2d) | **PENDING** |
| Leg 5 + `perf` capability-routing smoke (unchanged) | `AWS_PROFILE=aws-toolkit python3 scripts/smoke_capability_routing.py --legs 5,perf` | **PENDING** — record leg 5 pass/fail and p50/p95/p99 per runbook §3 |
| Local Studio dead-letter walkthrough | `GALAXY_EVENT_HUB_PROXY_TARGET=https://<Galaxy-dev-EventHub EventHubApiUrl output> VITE_EVENT_HUB_API_BASE_URL=/ npm run dev -w apps/studio` (127.0.0.1:5174, `/operations/dead-letter`) | **PENDING** |
| Shared smoke after release | `node scripts/smoke-test.mjs` | **NOT RUN** — blocked before release |

## 6. Cost assessment — idle cost 0

- The change adds **no AWS resource**, no IAM change, no queue/table/bucket/function/secret/AppSync API and no always-on or hourly-charged component; the preview listed no standing-charge resource and no deletion.
- Existing fixed charge (WAF web ACL ≈ 8 USD/month, ADR-0048) is pre-owned and unchanged. Demo runs pay only per-request/per-storage use of existing services; the demo listener's queue (`galaxy-eventhub-walking-skeleton-demo`), DLQ and rule come from the delivered `POST /hub` registration.

## 7. Rollback

- Nothing was released in this attempt, so no rollback is required now.
- After a successful release: revert the Studio change and redeploy the previous bundle through the same release path. Configuration the demo creates is data (integration-hub registry entries and mappings, catalog artifacts, CPQ template row, simulator config): simulator state clears with `POST /_sim/<sys>/reset`; the hub listener unregisters with `DELETE /tmf-api/event/v4/hub/{id}`; created catalog artifacts have no DELETE route and stay as run-suffixed demo data (documented cleanup / dev teardown per `docs/runbooks/deploy-dev.md` §5).

## 8. Cleanup commands (after the operator runs the live demo or the local Studio walkthrough)

From `docs/runbooks/walking-skeleton-demo.md` §6–§7; bases come from `infra/cdk-outputs.dev.json` (`Galaxy-dev-IntegrationHub.ApiUrl` as `HUB_URL`, `Galaxy-dev-EventHub.EventHubApiUrl` as `EVENT_URL`, the simulator `ApiEndpoint` outputs as `COSMOS_URL` / `OSO_URL` / `CPQ_URL`). The operator supplies their own admin access token at run time; none is recorded here.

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

Dev teardown: `docs/runbooks/deploy-dev.md` §5 (full teardown and per-stack teardown instructions). By AGENTS.md §4.4 dev teardown is decided and run by a person, not by a specialist: `node scripts/release.mjs teardown --target=dev` (interactive confirmation; separate teardown approval required). No teardown was requested or run.

## 9. Next steps for the director

1. Commit the 24 uncommitted product files (and the remaining change files) on `change/wire-walking-skeleton-demo` so the release can be traced to a commit (AGENTS.md §4.4 exit 3: "asks for a commit → do that, repeat the test and reviews, and release again").
2. Confirm the expected plan given dev is at `44e9bafb` and HEAD is `ac0f258c`: the preview shows all 29 stacks would be released (code/asset/description-only differences from the 13 merged commits in between, plus this change's Studio bundle), with no deletion, no standing charge and no busy/missing stack.
3. Re-dispatch deploy task 5.1; attempt 2 re-runs `node scripts/release.mjs preview --target=dev`, then `node scripts/release.mjs apply --target=dev` once, then `node scripts/smoke-test.mjs`, and updates this report with the release and smoke results.

No secret, token or password is recorded in this report.
