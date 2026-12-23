# Deploy report: add-project-documents-and-notes (task 10.1)

**Status: PASS — deployed to dev, migrations applied, smoke + demo dry-run 25/25 green.**
Stage: deploy · agent: devops-engineer · date: 2026-12-23 · region: us-east-2 · profile: aws-toolkit

## 1. What was deployed

`Galaxy-dev-ProjectManagement` (`--exclusively`, so the drifted dependency stacks were not touched).
The stack is **UPDATE_COMPLETE**. Additive deltas (per the pre-deploy changeset-accurate diff):
`DocumentPolicySeed` CR + function/role/provider/log-group (RC-PD-1 seed-once),
`HubRegistrationFlowback` CR + `ProjectFlowbackQueue`/`Dlq`/`QueuePolicy` + consumer function + ESM +
log-group/role + `FlowbackQueueUrl` output; `DocumentsBucket` += 1-day staging lifecycle rule;
router execution role += prefix-scoped `project-documents/*` + `project-documents-staging/*` grants +
exact-ARN `ssm:GetParameter`; API function code zip + `GALAXY_AUTH_AUDIENCE` extended (notifications
M2M client added, none removed). **No deletions, no live-resource replacements** (the `Migrations` CR
"may be replaced" is the established idempotent re-run pattern, ledger-guarded).

### Preflight — all green
- `aws sts get-caller-identity` — account 203407759531, `AccountFullAccessRole`, credentials live.
- `aws freetier get-account-plan-state` — `accountPlanType: FREE`, `ACTIVE`.
- `CDKToolkit` bootstrap present in us-east-2 (`CREATE_COMPLETE`).

### Synth + cdk-nag — clean
- `npx cdk synth` — synthesized, **nag-clean** (the only annotation is the pre-existing
  `Orchestration/PlanItemFunction` durability INFO — not this stack).
- `infra/test/project-management-stack.test.ts` — **56/56 pass**; migration-bundle parity test green
  (14/14 after the runner fix added 3 recovery tests).

## 2. The two deploy failures and the infra fixes (both in scope, both committed)

The prior attempt (log entry 28) failed on the 0029 `ADD COLUMN NOT NULL DEFAULT` defect — fixed by
backend-developer in 7c8cf348 and verified in the bundle (commit 47b3fc33). This retry surfaced two
**new, infra-owned** failures, both fixed and committed:

### 2.1 MigrationFunction timeout (commit 01094b77)
The first deploy attempt failed at the Migrations CR: **Task timed out after 300 s**. Diagnosis from
the DSQL `schema_migrations` ledger: the run had applied **0029–0070** (33 migrations, ledger-verified
with timestamps) and was killed at 04:35:39 while waiting on the 0071 async index job — **not a hang,
not a stuck job** (all `sys.jobs` completed): the batch's ~15 async DDL jobs each take 10–45 s
(observed), cumulatively exceeding the 5-minute function timeout. **Fix:** `MigrationFunction` timeout
5m → 10m (`infra/lib/project-management-stack.ts`), with the rationale in a comment. CloudFormation
rolled the first attempt back cleanly (verified: every new resource `DELETE_COMPLETE`, no SSM
parameter, no queues).

### 2.2 Interrupted-run recovery in the migration runner (commit b15b2f9b)
The second attempt failed fast: `DuplicateTable: relation "project_note_project_created_idx" already
exists` at 0071. Root cause: the killed run's async index job **completed** (the index exists) but the
Lambda died before the ledger write — a plain retry re-runs the `CREATE INDEX ASYNC` and fails. The
runner's "idempotent" claim only held when the ledger write succeeded. **Fix (infra-owned code,
`infra/lambda/project-management-migrations/`):** for `CREATE [UNIQUE] INDEX ASYNC` migrations the
runner now recognises the already-exists error (sqlstate 42P07 / "already exists"), **verifies the
index really exists in `pg_indexes`**, and records the version instead of failing; any other error (or
a missing index) is re-raised unchanged. 3 new unit tests (recovery, missing-index re-raise,
non-index statements never recover); 14/14 pass; ruff + mypy clean.

**Cross-component risk raised (board, red-flag to backend-developer):** the same interrupted-run gap
exists in the shared `galaxy_common.db.migrate` runner (`packages/py-common/src/galaxy_common/db.py`)
used by every other stack's migration CR — a killed run there would fail the same way on retry.

### 2.3 The successful deploy
Third attempt: **UPDATE_COMPLETE in 182 s**. Verified:
- migrations **0029–0122 all in the `schema_migrations` ledger** (including the 0071 recovery, the
  DSQL-fixed 0029/0031/0050/0051/0115/0116/0117/0122 and the pd migrations 0060–0073);
- SSM `/galaxy/dev/project-management/document-policy` **seeded** (25 MB max, the 9-type MIME
  allow-list) — ARN
  `arn:aws:ssm:us-east-2:203407759531:parameter/galaxy/dev/project-management/document-policy`;
- `FlowbackQueueUrl` output present; stack outputs merged into `infra/cdk-outputs.dev.json` via
  `node scripts/merge-cdk-outputs.mjs Galaxy-dev-ProjectManagement` (**merge, never clobber** —
  m-2515 lesson applied; 24 stacks preserved, the deploy ran without `--outputs-file`).

## 3. Endpoints (from the merged outputs)

| Output | Value |
|---|---|
| `ApiEndpoint` | `https://qxxnzyqq9c.execute-api.us-east-2.amazonaws.com` |
| `DocumentsBucketName` | `galaxy-dev-project-management-documents` |
| `FlowbackQueueUrl` | `https://sqs.us-east-2.amazonaws.com/203407759531/galaxy-eventhub-project-management-flowback` |
| `DeliveryQueueUrl` | `https://sqs.us-east-2.amazonaws.com/203407759531/galaxy-eventhub-project-management` |
| `CommandQueueUrl` | `https://sqs.us-east-2.amazonaws.com/203407759531/project-management-commands` |

Policy-parameter ARN:
`arn:aws:ssm:us-east-2:203407759531:parameter/galaxy/dev/project-management/document-policy`.

## 4. Smoke + demo dry-run — 25/25 green

Runner: `scripts/smoke_project_documents.py` (committed; re-runnable). Tokens: programmatic
`USER_PASSWORD_AUTH` sign-in as the seeded `galaxy-admin`/`galaxy-pm` users (passwords from Secrets
Manager — the tests/integration pattern). Project: the existing customer-a project
`5a7fbdca-69e5-42e4-9886-c93c107a30f6` (reused; site-a `f5759f99-…`, spec
`a2925c13-1721-4b26-bb66-956bcb5234c8` resolved from the project's orders via DSQL + product-ordering).

| # | Check | Result |
|---|---|---|
| D1 | `siteSurveyReport` in the vocabulary via the SSM edit — **no deploy** | PASS |
| 1 | 30 MB upload rejected — `400 FileTooLarge` ("exceeds the configured maximum of 26214400 bytes"), nothing stored | PASS |
| 1b | `.exe` (`application/x-msdownload`) rejected — `400 UnsupportedMimeType` | PASS |
| 2 | PDF accepted — intent → presigned PUT → confirm → **version 1** | PASS |
| 3a | version 2 confirmed | PASS |
| 3b | versions `[1, 2]` listed, `2` current (badge 1→2) | PASS |
| 3c/3d | version 1 authorize+presign → **v1 bytes retrievable** (`%PDF`) | PASS |
| 4a–4d | note create (201) → listed → author delete (204) → gone | PASS |
| 5a | `permit` + `siteSurveyReport` requirements configured (admin, 201) | PASS |
| 5b | PM requirement create refused — `403` (admin-only gate) | PASS |
| 5c/5d | `GET /documentRequirementStatus` 200, lists both required types | PASS |
| 5e | site-scoped status shape (aggregate + items) | PASS |
| 6a | SSM `maxFileSizeBytes` tightened 25 MB→10 MB — **live within the 30 s TTL, no deploy** | PASS |
| 6b | original policy restored within TTL | PASS |
| D3a | site-scoped permit upload (site scope) — version 1 | PASS |
| D3b | site status: `permit` **satisfied**, `siteSurveyReport` **missing**, aggregate `false` | PASS |
| D4a/4b | demo site note create (201) + author cleanup (204) | PASS |
| D5 | auditor status view (computed, read-only: `satisfied`/`items`/`checkedAt`) | PASS |

**Fail-closed 503 path:** not inducible against shared dev without taking product-ordering down; it
is proven by the test stage — contract test
`test_policy_unavailable_documents_notes_503_fail_closed` and the integration suite
(`factory/test-report.md`: status read-forward outage → 503 `UpstreamUnavailable`, `satisfied` never
computed; SSM cold outage → 503 `PolicyUnavailable`). The 200-path shape is verified above (5c–5e).

**Demo portal-click legs:** the demo script's portal steps are UI-only (hosting is a later roadmap
item); its curl-oracle legs — the API verification of every step — are the D1–D5 checks above, all
green. The portal UI behaviour is covered by the test stage (unit + the delivered components).

**Demo state left in dev (by design, RC-PD-1):** the SSM parameter keeps
`customDocumentTypes: ["siteSurveyReport"]` (the demo setup edit persists across redeploys — the
point of the seed-once CR) and the two `documentRequirement` rows persist (the auditor gate stays
queryable). The seeded `maxFileSizeBytes`/MIME defaults are restored. Demo-doc cleanup section
covers reverting if wanted.

## 5. Idle-cost assessment

**No hourly-charged or idle-cost resources.** The additive resources are all scale-to-zero /
Free-plan: SQS queue + DLQ (per-request), Lambda functions (invoked on demand; the seed function ran
once), SSM parameter (free), S3 lifecycle rule (no cost), EventBridge rule (free). The DSQL cluster
is shared and pre-existing.

## 6. Rollback notes & cleanup

- **Rollback:** the stack is UPDATE_COMPLETE; a rollback of this change's deltas is
  `npx cdk deploy Galaxy-dev-ProjectManagement` against the pre-change template, or teardown below.
  The two failed attempts rolled back automatically and were verified clean (no leaked resources).
- **Cleanup command:** `npx cdk destroy Galaxy-dev-ProjectManagement --profile aws-toolkit`
  (removes the stack; the seed CR deletes the SSM parameter with it; documents/notes/requirements
  are disposable demo data in the shared DSQL cluster). Full teardown list: `docs/runbooks/deploy-dev.md` §5.

## 7. Artifacts

- Commits: `01094b77` (timeout fix), `b15b2f9b` (runner recovery + tests), plus the smoke script and
  this report (deploy commit).
- `infra/cdk-outputs.dev.json` — refreshed via the merge script (24 stacks).
- `scripts/smoke_project_documents.py` — the re-runnable smoke + demo dry-run runner.
- Board: m-2515 reply (merge-pattern compliance), red-flag to backend-developer (py-common runner
  gap), review-request to code-reviewer (the two infra fixes).