# Deploy report: harden-studio-shell-and-admin

- **Change:** `harden-studio-shell-and-admin` (tasks 7.1 and 7.2)
- **Run:** `8bc519ab-1c0d-4bb4-b4e3-15f386ee56c1` · attempt 1 · stage `deploy`
- **Agent:** `devops-engineer`
- **Workspace:** `/Users/sudhamanc/Desktop/Github/Galaxy2.0-worktrees/harden-studio-shell-and-admin`
- **Branch:** `change/harden-studio-shell-and-admin` · **HEAD:** `9ec87ce1` (base; equals `origin/main`, 0 commits ahead)
- **Evidence at assignment:** digest `e42ecded2699b2b21b7ea775537e499b0437955b2ab37b4aa0dfde09aaafb534`, testRun `a429dd3c-d203-401e-9728-7f763cf5e54e:1`, validationRun `e0954ba5-bb89-49d9-8de6-93b7a20c2e30:1`; `factory/review-code.md` and `factory/review-security.md` both PASS; `factory/test-report.md` PASS.
- **Deploy status:** **BLOCKED — not deployed.** The one pre-approved release command exited **3** (safety stop) on an expired AWS session. Dev was left untouched. Tasks 7.1 and 7.2 are **not** complete; the post-release checks are pending (none marked passed without a run).

## 1. Preflight (not deployment)

| Check | Exact command | Result |
|---|---|---|
| Infra synth + cdk-nag | `npm run synth --workspace @galaxy/infra` | **PASS** — exit 0, `Successfully synthesized to …/infra/cdk.out`. `cdk-nag` `AwsSolutionsChecks` is a policy-validation plugin (`infra/bin/galaxy.ts:63`) whose errors fail synth; no nag findings were reported. Only pre-existing construct annotation: `Galaxy-dev-Orchestration/PlanItemFunction` durability information (`Annotation::aws-lambda:Function.DurableConfig`). |
| AWS identity | `aws sts get-caller-identity --profile aws-toolkit --region us-east-2 --output json` | **FAIL** — `Your session has expired. Please reauthenticate using 'aws login'.` |
| Installed packages vs lock | `node scripts/release.mjs` checkSource equivalent (git diff of `package-lock.json` vs `node_modules/.package-lock.json`) | **PASS** — 0 drifted packages (`npm ci` not needed). |
| Shared release state | `$GIT_COMMON/galaxy-dev-release.json` / `galaxy-dev-release.lock` | No lock held. Last recorded dev release: `5779f54c` from `change/wire-walking-skeleton-demo` (29 stacks, `2027-01-01T09:32:40Z`). |

## 2. Release command, exit code and reason (task 7.1)

Exact command (run once, from the checkout root, no wrapper):

```bash
node scripts/release.mjs apply --target=dev
```

**Exit code: 3** — printed output:

```text
STOPPED
No valid AWS session. A person must run: aws login --profile aws-toolkit
aws: [ERROR]: Your session has expired. Please reauthenticate using 'aws login'.
```

Cause: the AWS CLI profile `aws-toolkit` session has expired; `release.mjs` `login()` stops before any CloudFormation call. Dev was not touched (no change sets, no stack updates, no outputs refresh, no smoke run). The stop was not worked around.

**Blocking question for the director** (the session was not escalated to the human directly): a person must run `aws login --profile aws-toolkit`, then the deploy stage must be re-dispatched.

**Second stop that would follow once the session is valid (recorded in advance):** `release.mjs` `checkSource()` refuses any uncommitted product file (`git status --porcelain -z --untracked-files=all`, excluding `openspec/`, `.opencode/board/`, `.opencode/agents/`, `docs/`). This checkout has **61** such product files uncommitted on `change/harden-studio-shell-and-admin` at `9ec87ce1` (`apps/studio/**`, `infra/bin/galaxy.ts`, `infra/lib/model-registry-stack.ts`, `infra/lib/web-hosting-stack.ts`, `infra/test/web-hosting-stack.test.ts`, `infra/lambda/seed/**`, `tests/contract/…`, `tests/integration/…`, `tests/security/…`, `tests/e2e/studio-shell-and-admin.spec.ts`). The release would stop with `Commit these first, so the release can be traced: …` unless the director commits them on the change branch before re-dispatching. (Per AGENTS.md §4.4 a stop naming a commit is resolved by the factory director committing and repeating tests/reviews, then releasing again; specialists do not run Git writes.)

## 3. What the release would have carried (static diff inspection, not a CDK plan)

The plan/diff step never ran (login stops before `plan()`). From `git diff` against base `9ec87ce1`:

1. **Studio app bundle** (`Galaxy-dev-WebHosting` CloudFront distribution + S3 app assets) — grouped navigation, `/admin/roles`, `/admin/model-registry`, `/admin/audit`, client wiring, dev proxy (dev-only, not in the bundle), sign-out cache reset. Deployed first in the release order (apps built before synth).
2. **Dev seed** (`Galaxy-dev-Identity`, seed custom resource content-hash change) — `store.ensure_system_role('admin', 'Platform administrator — sees all customers and all admin APIs.')`: inserts the `admin` `identity_role` row with `is_system = true` when absent; converges an existing non-system `admin` row with one parameterized `UPDATE identity_role SET is_system = true, description = %s WHERE name = %s AND is_system = false`. No new Cognito group, user, `identity_user_role` row, resource, IAM or secret.
3. **Deferred hosting lines** (`Galaxy-dev-WebHosting`, `Galaxy-dev-ModelRegistry`) — `PREFIX` adds only `modelRegistry: '/tmf-api/modelRegistryManagement/*'`, Studio API pick adds only `modelRegistry`, Studio runtime config adds `VITE_MODEL_REGISTRY_API_BASE_URL: '/'`, `bin/galaxy.ts` passes `modelRegistry.apiEndpoint`, `ModelRegistryStack.apiEndpoint` property. No new origin, CSP entry, IAM, secret or resource.
4. **Verification** — `node scripts/smoke-test.mjs` and the operator-gated checks of section 5.

No resource would be replaced or deleted, and no stateful resource (DSQL cluster, DynamoDB table, bucket, queue, event bus, secret, policy store, Cognito user pool) changes.

**Cost / idle note:** no new resource; no hourly-charged resource; no new queue, secret, table or Lambda function. The change is a new S3/CloudFront app asset set, one additive CloudFront behavior, one runtime-config value and an idempotent existing-seed re-run. Idle cost unchanged (≈ $0). No ADR needed.

## 4. Smoke test

`node scripts/smoke-test.mjs` — **not run (SKIP)**. The release flow only runs it after a successful apply (exit 0); the release stopped at exit 3 before any deploy. Additionally the checkout has no `infra/cdk-outputs.dev.json` (outputs refresh never ran) and the AWS session in `aws-toolkit` is expired. Nothing was deployed, so there is nothing new to smoke.

## 5. Task 7.2 — post-release dev verification (all operator-gated, all pending)

No check below has been run: the release did not deploy and the AWS session is expired. Every row is **pending** until the release exits 0. One live check at a time; never during a release (dev Lambda concurrency limit 10). Shell setup from `docs/runbooks/studio-shell-and-admin.md` §0 (`ID_URL`, `ID_BASE`, `MR_URL`, `MR_BASE`, `STUDIO_URL`, `WEB_CLIENT_ID`, `sign_in`; passwords are read from Secrets Manager at run time and never printed).

| # | Check | Exact command / click path | Status |
|---|---|---|---|
| 5.1 | Release applied | `node scripts/release.mjs apply --target=dev` → exit 0 | **pending** (exit 3: expired AWS session; plus 61 uncommitted product files as in §2) |
| 5.2 | Seeded `admin` system role on dev (task 4.1; run by the release flow's `Galaxy-dev-Identity` seed custom resource) | `curl -s "$ID_BASE/role?limit=50" -H "Authorization: Bearer $ADMIN_TOKEN" \| jq -r '.[] \| select(.name == "admin") \| "\(.name) isSystem=\(.isSystem) description=\(.description)"'` — expect one line `admin isSystem=true description=Platform administrator — sees all customers and all admin APIs.` | **pending** (needs 5.1) |
| 5.3 | Local Studio through dev proxy starts | `VITE_COGNITO_DOMAIN=https://<cognito-hosted-ui-domain> VITE_COGNITO_CLIENT_ID=$WEB_CLIENT_ID VITE_COGNITO_REDIRECT_URI=http://localhost:5174/ VITE_IDENTITY_ACCESS_API_BASE_URL=$ID_URL VITE_MODEL_REGISTRY_API_BASE_URL=/ GALAXY_MODEL_REGISTRY_PROXY_TARGET=$MR_URL npm run dev -w apps/studio`; open `http://localhost:5174/`, sign in as `galaxy-admin` | **pending** (needs 5.1 for outputs) |
| 5.4 | `/admin/roles` — `admin` lists as `System role`, name read-only, canonical description | Local Studio (`127.0.0.1:5174`) → Admin area → Role definitions; click `role-edit-<admin-id>`; check `role-form-name-readonly`, label `Role name (system role — not editable)`, no input control, description `Platform administrator — sees all customers and all admin APIs.`; Escape closes with no request and focus returns to the Edit button | **pending** |
| 5.5 | `/admin/model-registry` — profiles `reasoning`/`fast` and the `order-intake` binding present | Local Studio → Admin area → Model registry; confirm two active profiles and `order-intake` → `reasoning` (create them per `docs/demo/harden-studio-shell-and-admin.md` §Setup precondition 2 if absent — the model-registry stack has no seed) | **pending** |
| 5.6 | Act 5 rebind `order-intake` `reasoning` → `fast`, one command request with `Idempotency-Key` | Local Studio → `/admin/model-registry` → `agent-binding-rebind-<binding-id>` → Agent read-only `order-intake`, Profile select `fast` → `agent-binding-form-save`; network shows exactly one `PATCH /agentModelBinding/<binding-id>` with `Content-Type: application/merge-patch+json`, `Idempotency-Key`, `X-Correlation-Id`; bindings list re-reads and shows `order-intake` → `fast` | **pending** |
| 5.7 | Connectivity test sends no `Idempotency-Key` and no body; result `healthy` or the platform reason | Local Studio → `/admin/model-registry` → `model-profile-test-<fast-id>`; network shows one `POST /modelProfile/<fast-id>/test` with no `Idempotency-Key` and no body; result region `model-registry-connectivity` shows `fast`, `healthy` or `unhealthy` with the platform `reason`, `testedAt`; profiles list unchanged | **pending** |
| 5.8 | Registry audit shows the rebind old → new | Local Studio → `/admin/audit` → `audit-trail-registry`; `registry-audit-row-<id>` shows `binding.rebind`, `order-intake`, `profileName: reasoning → fast` (`registry-audit-change-<rowId>-<index>`), actor, correlation id, timestamp. CLI: `curl -s "$MR_BASE/registryAuditEntry?limit=200" -H "Authorization: Bearer $ADMIN_TOKEN" \| jq -r '.[] \| select(.action == "binding.rebind") \| "\(.actor) \(.action) \(.targetName): \(.changedFields[] \| "\(.field) \(.oldValue) -> \(.newValue)") \(.correlationId)"'` | **pending** |
| 5.9 | Non-admin refused at `/admin/roles`, `/admin/model-registry`, `/admin/audit` with zero admin API requests | Second browser profile, sign in as `galaxy-pm`; navigation shows only Reference data and Users and groups; open each of the three addresses with the network panel open → `AccessRefused` (`access-refused`, `This screen requires one of these roles: admin.`), zero requests to `/role`, `/modelProfile`, `/agentModelBinding`, `/auditEntry`, `/registryAuditEntry`; CLI: `curl -si "$ID_BASE/role?limit=50" -H "Authorization: Bearer $PM_TOKEN"` → 403 TMF `Error`, `reason` `Forbidden`, echoed `X-Correlation-Id` | **pending** |
| 5.10 | Delivered screens behave as delivered | Local Studio as `galaxy-admin`: open `/operations/reference-data`, `/operations/orders`, `/operations/dead-letter`, `/admin/users-and-groups` | **pending** |
| 5.11 | Hosted Studio: runtime config carries same-origin model-registry address | `curl -s "$STUDIO_URL/runtime-config.js" \| grep -o "VITE_MODEL_REGISTRY_API_BASE_URL[^,}]*"` → `VITE_MODEL_REGISTRY_API_BASE_URL: '/'` | **pending** (requires a release that includes the task 4.2 hosting lines; this change carries them, pending release) |
| 5.12 | Hosted Studio: six forwarded Studio paths incl. `/tmf-api/modelRegistryManagement/*`; unauthenticated model-registry call reaches the API (TMF auth error, not SPA `200`) | `curl -s -o /dev/null -w '%{http_code}\n' "$STUDIO_URL/tmf-api/modelRegistryManagement/v1/modelProfile?limit=200"` → authentication error (TMF `Error`), not `200` SPA fallback | **pending** (needs 5.1) |
| 5.13 | Hosted Studio: sign in as `galaxy-admin` at `$STUDIO_URL`, open `/admin/model-registry` (profiles and bindings list same-origin), perform the Act 5 rebind `order-intake` `reasoning` → `fast`, open `/admin/audit` and see `profileName reasoning → fast` — **with no deployment**; repeat the non-admin refusal walk (5.9) and the delivered-screens walk (5.10) | Browser at `$STUDIO_URL`; network panel confirms same-origin `/tmf-api/modelRegistryManagement/v1/*` calls; verify no deployment occurred (no release run between rebind and audit read) | **pending** (needs 5.1) |

No endpoint or URL was created or changed by this run; the release created no resources. Expected endpoint keys for the operator commands come from `infra/cdk-outputs.dev.json` after a successful release: `Galaxy-dev-IdentityAccess/IdentityAccessApiUrl`, `Galaxy-dev-ModelRegistry/ApiEndpoint`, `Galaxy-dev-WebHosting/StudioUrl`, `Galaxy-dev-Identity/UserPoolClientId`.

## 6. Rollback guidance

Nothing was deployed by this run, so no rollback is needed now. For a future successful release:

- **App:** redeploy the previous Studio bundle release (or re-run a release from the previous commit). The change is additive routes, navigation entries and screens; no API, contract or data changes.
- **Infrastructure:** the deferred hosting lines are additive distribution rules (one forwarding prefix, one API-pick entry, one runtime-config value) plus the read-only `apiEndpoint` property; the previous infrastructure release removes them. No origin, CSP entry, IAM role, secret or resource was added.
- **Seed:** the `admin` `identity_role` row is a get-or-create/`ensure_system_role` row; re-running the seed is idempotent and inserts nothing twice. Do not delete or rename the row by hand.
- **Data:** no data rollback exists — no table, migration or data is rewritten by this change; role/profile/binding changes are ordinary platform writes undone through the screen/API. Removing the forwarding lines only makes hosted model-registry reads fail closed into the retryable error state; never widen a Cedar permit to make it work.

## 7. Cleanup

Nothing was created by this run, so no cleanup is required. The project's dev teardown command is human-only (a person, in a terminal):

```bash
node scripts/release.mjs teardown --target=dev
```

(Stack-level equivalent: `npx cdk destroy --all --force --profile aws-toolkit` from `infra/`, with `AWS_REGION=us-east-2`.) Teardown requires fresh, explicit human approval and was not requested or run.

## 8. Board thread m-5830 (red-flag, minor, addressed to devops-engineer)

**Finding (by tech-writer):** `uv run --directory infra/lambda/seed mypy --strict` over the whole package reports 2 `dict-item` errors in `infra/lambda/seed/tests/test_seed.py` at lines 92 and 176 (`email` `str | None` assigned into `dict[str, str]`), while `ruff check .` and `mypy src` are clean.

**Verified in this checkout:**
- `uv run --directory infra/lambda/seed mypy --strict src tests` → `tests/test_seed.py:92: error: Dict entry 1 has incompatible type "str": "Any | None"; expected "str": "str" [dict-item]` and `tests/test_seed.py:176: error: Dict entry 0 has incompatible type "str": "str | None"; expected "str": "str" [dict-item]`; `Found 2 errors in 1 file (checked 6 source files)`.
- `uv run --directory infra/lambda/seed mypy src` → `Success: no issues found in 5 source files`.
- `uv run --directory infra/lambda/seed pytest tests -q` → `21 passed`.
- Both offending lines exist on base `9ec87ce1` (base line numbers 90 and 172, same code) — pre-existing, not introduced by task 4.1.

**Decision: leave advisory (not fixed in this stage).** The deploy assignment freezes code and limits writes to `factory/deploy-report.md`; the errors are in the seed **test** file, not the seed source; the runbook's documented seed checks (`pytest tests -q`, `ruff check .`, `mypy src`) are all clean. Recorded here as a pre-existing advisory for the seed-test owner; a fix (typing the `email` value as `str | None` in the test fake or the mock dict) belongs in a separate build task on `infra/lambda/seed/tests/test_seed.py`, not in this deploy. No handoff `rootCause` entry — no code was changed.

## 9. Issues routed

None. The release stop is an environment precondition (expired AWS session) plus the uncommitted-checkout precondition; both are resolved by the human (`aws login --profile aws-toolkit`) and the director (commit the change branch, repeat checks if required, re-dispatch the deploy stage). No application defect was observed, and no route to an owning developer is opened.

No secret, token or password value appears in this report (only secret **names** and variable placeholders).
