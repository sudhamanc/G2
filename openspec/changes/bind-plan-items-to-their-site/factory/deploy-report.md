# Deploy report: bind-plan-items-to-their-site

Status: **BLOCKED** — the dev release has **not** run. `node scripts/release.mjs preview --target=dev`
exited **3** at its login gate (`No valid AWS session. A person must run: aws login --profile aws-toolkit`).
Task 5.1 is not complete; no stack was changed, no smoke test was run, and dev still runs `5779f54c`.

Run: `a0d32cc2-cdc8-4d24-a533-22e26a8bda40` · attempt 1 · stage `deploy` · 2027-01-01
Checkout: branch `change/bind-plan-items-to-their-site` · commit `8e2f56b6` (base revision; the change's
product files are uncommitted in the worktree) · worktree `bind-plan-items-to-their-site`
Gates at entry: validationRun `35c5034b-18cc-4958-bca4-9a148cb5fafd:1`; testRun `16a11c8d-3ddb-4cb2-8756-40e3bef24e56:1`;
implementation digest `834b49865edc1e232240b20e4647a2d4fd0e18d43345414a62a20cc623a8a72b`; `factory/review-code.md` PASS;
`factory/review-security.md` PASS.

## 1. Preflight — BLOCKED (expired AWS session)

- `aws sts get-caller-identity --profile aws-toolkit` → exit 255:
  `aws: [ERROR]: Your session has expired. Please reauthenticate using 'aws login'.`
- No account identity, free-tier plan state (`aws freetier get-account-plan-state --profile aws-toolkit`) or
  bootstrap check (`aws cloudformation describe-stacks --stack-name CDKToolkit --region us-east-2`) could be
  made — all require a valid session.
- **Exact command the human must run:** `aws login --profile aws-toolkit`.

## 2. Plan — `node scripts/release.mjs preview --target=dev` → exit 3 (no plan produced)

Observed output (full):

```text
STOPPED
No valid AWS session. A person must run: aws login --profile aws-toolkit
aws: [ERROR]: Your session has expired. Please reauthenticate using 'aws login'.
```

- The preview exits at its login gate before building the web apps, synthesizing the stacks or comparing
  them with the live templates: no stack diff, no safety verdict and no "no safety check would stop this
  release" line were produced.
- **Expected scope for the re-dispatch** (design D8, tasks.md §5, proposal A6): an orchestration service
  build only — no CDK stack or resource change. The release also carries the simulator settings fix
  `6c858055` and the demo registration fix already on main (both in this branch's history; `6c858055` is an
  ancestor of `8e2f56b6`). This is expected, not observed in a diff.

## 3. Release — NOT RUN (and two further stop conditions are visible on this checkout)

- `node scripts/release.mjs apply --target=dev` was **not** run: the session is expired and the preview
  produced no plan. It would stop at the same login gate (`No valid AWS session`, exit 3) and must not be
  called until the conditions below are cleared.
- Two further stops `apply` would raise from this checkout (from `scripts/release.mjs` `checkSource()`,
  read-only inspection):

  1. **Uncommitted product files (19).** The release script's `dirtyFiles` over
     `git status --porcelain -z --untracked-files=all` (records `openspec/`, `.opencode/board/`,
     `.opencode/agents/` and `docs/` excluded) returns 19 product files:
     `contracts/asyncapi/orchestration.yaml`, `contracts/openapi/orchestration.yaml`,
     `scripts/demo-walking-skeleton.py`,
     `services/orchestration/src/orchestration/commands.py`,
     `services/orchestration/src/orchestration/plan_builder.py`,
     `services/orchestration/tests/conftest.py`, `services/orchestration/tests/test_commands.py`,
     `services/orchestration/tests/test_events.py`, `services/orchestration/tests/test_manual_tasks.py`,
     `services/orchestration/tests/test_plan_builder.py`, `services/orchestration/tests/test_reads.py`,
     `services/orchestration/tests/workflows/test_item_execution.py`,
     `tests/contract/test_orchestration_contract.py`, `tests/contract/test_walking_skeleton_demo.py`,
     `tests/integration/test_walking_skeleton_demo.py`, `tests/security/test_walking_skeleton_demo.py`,
     `tests/contract/test_plan_item_sites.py`, `tests/integration/test_plan_item_sites.py`,
     `tests/security/test_plan_item_sites.py`.
     `apply` would stop `Commit these first, so the release can be traced: …`. **Only the director commits**;
     commit these on the branch, then restore neutral prompts (`sync`) before re-dispatch.
  2. **The branch does not contain `origin/main`.** `origin/main` is `9ec87ce1` and is 3 commits ahead of the
     merge base `8e2f56b6` (`9ec87ce1`, `98b38b4f`, `8dbb4bc0` — all `docs(roadmap)` only). `apply` would
     stop `This branch is behind origin/main. Merge main first, or the release undoes merged work.` The
     director merges `origin/main` into the branch.

- Shared release state (`<git-common-dir>/galaxy-dev-release.json`): dev runs `5779f54c` from
  `change/wire-walking-skeleton-demo` at `2027-01-01T09:32:40Z`; `5779f54c` **is** contained in this branch,
  so the "dev runs a commit this branch does not contain" check does not fire. No release lock file present.
- Dev is unchanged: no change set was prepared or executed.

## 4. Smoke — NOT RUN

- `node scripts/smoke-test.mjs` was not run: it needs the refreshed outputs a release writes and a valid
  AWS session. The shared smoke inside `apply` never started. No smoke result is claimed.

## 5. Offline evidence for this change — PASS (V-12, idle cost 0)

- `git diff 8e2f56b6 -- infra` → **empty**: no IAM, Cedar policy, secret, parameter, queue, schedule,
  function, API, mapping or other resource change.
- `git diff 8e2f56b6 -- services/orchestration/migrations` → **empty**: no DDL, index or migration.
- `git diff 8e2f56b6 -- packages/api-clients/src/generated` → **empty**: the generated client is not
  regenerated (proposal A7 follow-up).
- No synth/`cdk-nag` task is therefore needed for this change: the release is a service build only.
- **Idle cost 0:** nothing is provisioned by this change. The existing fixed charge (CloudFront/WAF web ACL
  ≈ 8 USD/month, ADR-0048) is pre-owned and unchanged; the change creates no always-on resource.

## 6. Operator-gated checks — PENDING (none run; never marked passed without a run)

| Check | Exact command | Status |
|---|---|---|
| Live walking-skeleton demo | `AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py` | **PENDING** — not run (blocked: expired session, release not applied). Expected exit 0: the plan check asserts the plan state, 12 items carrying `site-a`/`site-b`/`site-c` (4 per site), pattern id and version, and item states; Cosmos and OSO accept the work with their `siteRef`; the scripted site failure is recovered from the fallout queue; the order `completed` |
| Leg 5 + `perf` capability-routing smoke (unchanged, inherited budgets) | `AWS_PROFILE=aws-toolkit python3 scripts/smoke_capability_routing.py --legs 5,perf` | **PENDING** — not run; record leg 5 pass/fail and p50/p95/p99 per `docs/runbooks/walking-skeleton-demo.md` §3 after an operator run |
| Pattern dry run with a one-site sample (unchanged preview) | `POST /tmf-api/serviceCatalogManagement/v5/fulfillmentPattern/{id}/dryRun` (sample naming one site; see `docs/demo/bind-plan-items-to-their-site.md` Beat 5) | **PENDING** — not run; expected `siteId: null` on every non-fan-out preview item |

## 7. Resources created, rollback and cleanup

- **Resources created by this change: none.** Nothing was deployed, replaced or deleted; dev remains at
  `5779f54c`.
- **Rollback:** not applicable (no release applied). If a later release fails, rollback is redeploying the
  previous orchestration build; plan items written under the new rule keep their `site_id` values as data and
  no schema is reversed (design › Migration Plan step 3).
- **Cleanup:** nothing is provisioned by this change, so the keep/cleanup decision on existing dev resources
  is the human's (AGENTS.md §4.4). Teardown reference: `docs/runbooks/deploy-dev.md` §5; dev teardown
  `node scripts/release.mjs teardown --target=dev` is interactive and needs a person's separate approval.
  Run-suffixed demo artifacts are cleaned per `docs/runbooks/walking-skeleton-demo.md` after an operator runs
  the demo. No teardown was requested or run.

## 8. Required to proceed

1. **Human:** `aws login --profile aws-toolkit` (session expired).
2. **Director:** commit the 19 product files plus the change records on `change/bind-plan-items-to-their-site`,
   merge `origin/main` (3 `docs(roadmap)` commits) into the branch, restore neutral prompts, then re-dispatch
   task 5.1.
3. **On re-dispatch:** run `node scripts/release.mjs preview --target=dev` (expect exit 0 and the
   orchestration service build only), then the single pre-approved `node scripts/release.mjs apply --target=dev`
   once, then `node scripts/smoke-test.mjs`, and replace this report with the release result, stack list,
   outputs, smoke result and the operator-gated statuses.

## 9. Verification summary

| Check | Command / inspection | Result |
|---|---|---|
| Preflight | `aws sts get-caller-identity --profile aws-toolkit` | FAIL — session expired (exit 255); human runs `aws login --profile aws-toolkit` |
| Plan preview | `node scripts/release.mjs preview --target=dev` | FAIL — exit 3, `STOPPED / No valid AWS session. A person must run: aws login --profile aws-toolkit` |
| Release | `node scripts/release.mjs apply --target=dev` | SKIP — not run (expired session; preview produced no plan) |
| Shared smoke | `node scripts/smoke-test.mjs` | SKIP — not run (needs a release and a valid session) |
| Infra / migrations / generated client diff | `git diff 8e2f56b6 -- infra`; `git diff 8e2f56b6 -- services/orchestration/migrations`; `git diff 8e2f56b6 -- packages/api-clients/src/generated` | PASS — all empty (V-12; idle cost 0) |
| Release-readiness source checks | `scripts/release.mjs` `dirtyFiles` over `git status --porcelain -z`; `git rev-list --left-right --count origin/main...HEAD` | FAIL — 19 uncommitted product files; branch 3 behind `origin/main` (director resolves) |
| Operator-gated live checks | `scripts/demo-walking-skeleton.py`; `scripts/smoke_capability_routing.py --legs 5,perf`; pattern dry run | PENDING — not run |

No secret, token or password is recorded in this report.
