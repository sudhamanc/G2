# Code review: harden-studio-shell-and-admin

- **Verdict: PASS** (no blocker or major findings; advisory items listed below)
- **Implementation digest reviewed:** `9dcf30bd9de3e71e04cbcdff0d8e4c7976431dcee753b236b7121559c26e6c5d`
  — `evidence digest harden-studio-shell-and-admin` returned this value before
  the review began and again after it finished; it matches the digest handed to
  this stage.
- **Test receipt:** `testRun` `0eb9322c-abb1-4802-8e07-535758e70814:1`
  (validation run `e0954ba5-bb89-49d9-8de6-93b7a20c2e30:1`)
- **Run:** `0f10aa77-adbd-4d11-a90b-def14533e8e7`, attempt 1 (repeat review on the
  merged, re-tested checkout)
- **Branch / history:** `change/harden-studio-shell-and-admin` at HEAD
  `5ef9632d`; product commit `807656bb`; parent and merge-base with
  `origin/main` `896ec001`.
- **Reviewed by:** code-reviewer; all checks run in this checkout.

## Review history

- **First review** (run `441ef3c0-…`, digest `e42ecded…b534`, base `9ec87ce1`):
  PASS with advisory CR-1..CR-3, no blocker or major finding. The product code
  at digest `9dcf30bd` is the same product code (`807656bb`): the files under
  `apps/studio`, `infra`, `docs/demo`, `docs/runbooks`, `tests/contract`,
  `tests/integration`, `tests/security` and `tests/e2e` are unchanged since that
  review, and the only edits after the main merge are `5ef9632d` (two test-harness
  base-scope fixes, the test report and board messages) — confirmed by
  `git show 5ef9632d --stat`.
- **This review** covers the whole change at the merged digest again, the main
  merge delta, and the TH-1 / TH-2 test-harness changes called out in the
  handoff.

## Scope reviewed

Every file the change touches relative to its branch base `896ec001` was
re-read/verified:

- **App (`apps/studio`):** modified `src/App.tsx`, `src/lib/api/clients.tsx`,
  `src/lib/auth/config.ts`, `src/lib/roles.ts`, `src/router.tsx`,
  `src/routes/RootLayout.tsx`, `vite.config.ts`, `vite.proxy.ts`, `README.md`;
  new `src/lib/navigation.ts`, `src/lib/auth/SessionCacheReset.tsx`,
  `src/lib/a11y/useDialogFocusReturn.ts`, `src/routes/RouteLoading.tsx`,
  `src/components/{AdminScreenFrame,ConfirmDialog,RefusalBanner}.tsx`,
  `src/features/admin-common/{adminCommand,adminQueryKeys,adminResponse,adminState}.ts`,
  `src/features/role-definitions/{RoleDefinitionsScreen.tsx,RoleFormDialog.tsx,roleDefinitionsQueries.ts}`,
  `src/features/model-registry/{ModelRegistryScreen.tsx,ModelProfileFormDialog.tsx,AgentBindingDialog.tsx,modelRegistryFormat.ts,modelRegistryQueries.ts}`,
  `src/features/audit-trail/{AuditTrailScreen.tsx,AuditFilters.tsx,AuditEntryDetailDialog.tsx,auditTrailFormat.ts,auditTrailQueries.ts}`.
- **Infra (write-scope-granted tasks 4.1 / 4.2):**
  `infra/lambda/seed/src/galaxy_seed/{seed.py,store.py}`,
  `infra/lambda/seed/tests/test_seed.py`, `infra/lib/model-registry-stack.ts`,
  `infra/lib/web-hosting-stack.ts`, `infra/bin/galaxy.ts`,
  `infra/test/web-hosting-stack.test.ts`.
- **Tests:** the 12 Studio test files under `apps/studio/src/test/` plus
  `apps/studio/src/lib/navigation.test.ts`;
  `tests/{contract,integration,security}/test_studio_shell_and_admin.py`;
  `tests/e2e/studio-shell-and-admin.spec.ts`.
- **Docs:** `docs/demo/harden-studio-shell-and-admin.md`,
  `docs/runbooks/studio-shell-and-admin.md`.
- **Change records:** `proposal.md`, `specs/studio/spec.md`, `design.md`,
  `tasks.md`, `factory/{threat-model,test-report}.md`.
- **Delta since the first review:** `5ef9632d — tests/contract/test_studio_shell_and_admin.py`
  (TH-1), `tests/security/test_studio_shell_and_admin.py` (TH-2),
  `factory/test-report.md`.
- **Merged main delta (`9ec87ce1..896ec001`):** `contracts/openapi/orchestration.yaml`,
  `contracts/asyncapi/orchestration.yaml`, `services/orchestration/**`,
  `docs/adr/0053-plan-item-site-binding-at-creation.md`, the orchestration spec
  and its tests, `docs/roadmap/full-platform.md` and the walking-skeleton demo
  scripts/docs. None of it touches `apps/studio`, `packages/**`, the consumed
  `identity-access`/`model-registry` contracts, `openspec/specs/studio` or this
  change's docs.

`git diff 896ec001..HEAD --name-only -- contracts services simulators agents packages docs/architecture docs/adr CHANGELOG.md package.json package-lock.json uv.lock pyproject.toml`
is empty: this branch adds no production, contract, service, package or
shared-package change beyond the reviewed change. The modified
`openspec/changes/harden-studio-shell-and-admin/factory/log.md` and the two
untracked board messages in the working tree are director/board records, not
change code.

## Summary

The change still implements every requirement of the studio delta and the
design (HLD + LLD) at the merged digest:

- **Navigation and gating.** `lib/navigation.ts` `NAV_AREAS` + `canSeeEntry` is
  the one source for the grouped Operations/Admin areas; `RootLayout` filters by
  `useRoles()`. `ADMIN_ROLES = [ROLES.admin]` gates the three admin entries and
  the three routes, each mounted inside `<RoleGate roles={ADMIN_ROLES}>` so a
  gate miss renders `AccessRefused` naming `admin` and the gated child never
  mounts — component tests assert zero recorded calls and no screen test id.
- **Screens.** Role definitions (`/admin/roles`), Model registry
  (`/admin/model-registry`) and Audit trail (`/admin/audit`) consume only
  delivered operations through the generated clients; loading, empty, refused
  and error-with-correlation-id-and-retry states are all rendered; a failed read
  never renders an empty list; the audit screen keeps two independent list
  states.
- **Commands and idempotency.** One `Idempotency-Key` per submission or
  confirmation, reused on a 503/network retry with the same body, cleared on
  success, on an edit and on 400/409/403; the connectivity test sends no key and
  no body; the three `PATCH` operations send `application/merge-patch+json`.
- **Error mapping.** 403 → screen `AccessRefused` with the server reason and
  correlation id and `removeQueries` on the `admin` prefix; 400/409 →
  `RefusalBanner` (`role="alert"`) with the server reason, message and
  correlation id verbatim and list refresh via `onSettled`; 503/network and a
  non-JSON 200 SPA fallback → `ErrorState` with the correlation id (null for
  network/non-JSON) and a retry re-reading only the failed interface.
- **Secrets and accessibility.** Secret references only (no credential field
  anywhere, secret reference text field with help text); A11Y-1 focus return
  lives in `apps/studio` (`useDialogFocusReturn` + local `ConfirmDialog` on the
  delivered `Modal`) with `packages/ui-kit` unchanged; WCAG labels, live
  regions, text-plus-icon status, axe checks over every state and dialog.
- **Infra / seed.** Additive deferred hosting lines (six Studio forwarding
  paths, Studio API pick, Studio runtime config `VITE_MODEL_REGISTRY_API_BASE_URL: '/'`,
  `ModelRegistryStack.apiEndpoint`, `galaxy.ts` wiring) with no new origin, CSP
  entry, IAM, secret or resource; the seed converges the `admin` `identity_role`
  row to `is_system = true` with one parameterized `UPDATE` scoped to
  `name = %s AND is_system = false` and adds no group, user, user-role row,
  IAM or secret.

No blocker or major finding in the product code. The TH-1 and TH-2 test-harness
changes did not weaken any assertion (verified below). Advisory CR-1..CR-3 remain
open as non-blocking notes for the frontend owner, and one new advisory (CR-4)
and one merged-main observation (O-1) are recorded.

## TH-1 and TH-2 strictness check (the test-harness delta)

| Item | Change | Is any assertion weakened? |
|---|---|---|
| **TH-1** — `tests/contract/test_studio_shell_and_admin.py` `test_studio_contract__contracts__digest_guard_unchanged` | The pre-merge whole-set SHA-256 digest over all 36 contract files is replaced by: (a) the three pinned SHA-256 digests for the Studio-consumed contracts (`openapi/identity-access.yaml`, `openapi/model-registry.yaml`, `asyncapi/model-registry.yaml`); (b) the unchanged contract-file count (`CONTRACT_FILE_COUNT = 36`); (c) a new assertion that `git diff --name-only <merge-base HEAD origin/main> -- contracts` is empty and `git ls-files --others --exclude-standard contracts` is empty (no contract/AsyncAPI file changed or added by this change). | **No.** The absolute byte-pin still guards every Studio-consumed contract; the whole-set pin could not remain absolute once main legitimately edited `orchestration.yaml`. The new delta assertion is stricter than a whole-set pin for *this* change's edits (it reports the exact changed paths) and covers both committed and untracked files. The only reduction is that a change to a *non-consumed* contract already merged on main is allowed — which is the correct scope, not this change's edit. |
| **TH-2** — `tests/security/test_studio_shell_and_admin.py` `_base_ref()`, used by `_changed_paths()` (scope assertion) and `_added_lines()` (additive infra diff) | The fixed pre-merge base `9ec87ce1` is replaced by `git merge-base HEAD origin/main` (falling back to `main`, then `HEAD`). | **No.** `_changed_paths()` = `git diff --name-only <base>` + `git ls-files --others --exclude-standard`, so it still enumerates every file this change touches (including untracked) and still fails on any file under the banned prefixes or manifests. `_added_lines()` still scopes the additive-only infra check to this change's added lines. The fallback to `HEAD` only applies in a checkout with neither `origin/main` nor `main`, the same fallback shape the pre-merge code had. |

Both tests pass in this checkout (34/34 Python tests). Neither change touches
product code, and neither weakens the contract digest pin, the scope assertion or
the additive-diff assertion.

## Merged main delta — effect on this change

- Main's merge (`896ec001`) adds the plan-item-site work: orchestration
  `commands.py` / `plan_builder.py` changes, orchestration contract and AsyncAPI
  edits, ADR-0053, orchestration spec and tests, roadmap and walking-skeleton
  demo updates. **No file** in that delta touches `apps/studio`, `packages/**`,
  the consumed `identity-access`/`model-registry` contracts, `tests/contract/test_studio_shell_and_admin.py`,
  `tests/integration/test_studio_shell_and_admin.py` or this change's demo/runbook.
- The change's own behaviour is unaffected: its Studio, contract, integration and
  security suites are green at this digest, and the orchestration service change
  is not called by the admin screens (they call `identity-access` and
  `model-registry` only).
- **Merged-main observation O-1 (not a finding against this change):**
  `tests/security/test_plan_item_sites.py::test_threat_model__v12__no_infra_migration_package_ui_agent_simulator_or_generated_client_change`
  (from main, change `bind-plan-items-to-their-site`) hard-codes base commit
  `8e2f56b6` and asserts `git diff --name-only 8e2f56b6 -- infra packages apps …`
  is empty. On this branch it fails because this branch changes `apps/studio`,
  `infra/**` and `packages`-adjacent paths — i.e. the test fails for any later
  branch that touches those paths, not because of this change. It is outside
  this change's required suites and is recorded as a known environment note in
  `factory/test-report.md`; it should be fixed by its owner (test-engineer of
  the merged change) to scope the check to the branch merge-base or the change's
  own file list.

## Findings

| Id | Severity | Disposition | Owner | File:line | Problem |
|---|---|---|---|---|---|
| CR-1 | minor | advisory | frontend-developer | `apps/studio/src/features/model-registry/ModelRegistryScreen.tsx:26-28` | Header comment still says activate/deactivate is wired through "the delivered `ConfirmAction`", but the screen uses the local `ConfirmDialog` (A11Y-1). |
| CR-2 | minor | advisory | frontend-developer | `apps/studio/src/features/model-registry/modelRegistryFormat.ts:37-39,48-51,64-66,72-76`; `apps/studio/src/features/audit-trail/auditTrailFormat.ts:30-33` | Unused exported helpers (`formatChangedField`, `formatList`, `auditOutcomeTone`, `profileStateTriggerTestId`, audit `formatList`) are called only by tests; `auditOutcomeTone` duplicates the inline tone mapping in `AuditTrailScreen.tsx:142` and `AuditEntryDetailDialog.tsx:86`. |
| CR-3 | nit | advisory | frontend-developer | `apps/studio/src/features/model-registry/ModelProfileFormDialog.tsx:68-72` | `parseNumeric` returns `Number(trimmed)` with no finite check, so a malformed timeout/max-tokens entry yields `NaN`, serialised as `null` in the JSON body instead of being omitted. |
| CR-4 | minor | advisory | test-engineer | `tests/contract/test_studio_shell_and_admin.py:948-952` (`_git`) | The new TH-1 helper `_git` returns the `CompletedProcess` without asserting `returncode == 0` (the security suite's `_git` does assert it). If `git` fails (not a repository, missing binary, permissions), `stdout` is empty and the no-contract-delta assertion passes silently. |

### CR-1..CR-3 — unchanged from the first review (advisory)

The product code is unchanged since the first review, so CR-1 (stale header
comment), CR-2 (unused/speculative formatter exports and duplicated audit outcome
tone) and CR-3 (malformed numeric input serialises as `null`) stand exactly as
reported before. None affects observable behaviour, tests or security properties.

### CR-4 — TH-1 `_git` helper does not assert the git exit code (minor, advisory)

**Problem.** `_git()` in `tests/contract/test_studio_shell_and_admin.py` returns
the `CompletedProcess` and both new calls (`git diff --name-only base -- contracts`
and `git ls-files --others --exclude-standard contracts`) only read `.stdout`
without checking `returncode`. The companion helper in
`tests/security/test_studio_shell_and_admin.py` asserts `returncode == 0`
(`f"git {' '.join(args)} failed …"`).

**Why it matters.** The no-contract-delta check is the part of TH-1 that
protects contracts other than the three consumed ones; if git fails (not a git
checkout, missing binary, permission), the assertion silently sees no changed
paths and passes. The three consumed contracts remain protected by their pinned
digests, so the risk is limited to the non-consumed contract files.

**Suggested fix.** Assert `returncode == 0` in `_git` (mirroring the security
suite's `_git`), or check `completed.returncode == 0` at the two call sites.
Advisory only.

## Correctness against the spec delta and the design (re-verified at this digest)

| Requirement / design decision | Verified in code | Result |
|---|---|---|
| Shell groups navigation into Operations and Admin areas; every entry opens its own address; admin entries only to `admin`; Orders/Umbrella/Fallout to order-operations or admin; Dead letter to event-operator or admin; Reference data and Users and groups to everyone | `lib/navigation.ts` `NAV_AREAS` + `canSeeEntry`; `RootLayout.tsx` renders both area groups with `nav-operations`/`nav-admin` and `nav-area-*`; `router.tsx` registers `/admin/roles`, `/admin/model-registry`, `/admin/audit` beside `/admin/users-and-groups` | PASS |
| Three admin screens usable only by platform admins; non-admin sees `AccessRefused` naming the role, no data, zero requests; 403 renders access refused with reason and correlation id; access change needs a new token | `<RoleGate roles={ADMIN_ROLES}>` wraps each screen (`RoleDefinitionsScreen.tsx:197`, `ModelRegistryScreen.tsx:730`, `AuditTrailScreen.tsx:328`); gate miss renders before any hook mounts; 403 paths set screen refusal and call `removeQueries` on the `admin` prefix | PASS |
| Loading, empty and retryable failure states; never an empty list in place of a failed read; failed read shows correlation id and a retry that re-reads the failed interface | `DataTable` receives `isLoading`/`error`/`onRetry`/`correlationId`; `listState` precedence error→loading→empty; `expectList`/`expectRecord` throw on non-JSON 200 with no correlation id; two independent lists on the audit screen | PASS |
| Role definitions: list, create, update; system role name read-only with no input control; blank name rejected before a request; minimal merge-patch diff; empty diff sends nothing; refusals leave the list unchanged | `RoleDefinitionsScreen.tsx`, `RoleFormDialog.tsx` (`validate`, `buildAttempt`, `isSameBody` key reuse), `roleDefinitionsQueries.ts` (`onSettled` invalidate) | PASS |
| Admin commands carry one `Idempotency-Key` per submission/confirmation, reused on retry; duplicate applies once; connectivity test sends no key | dialogs keep `PendingCommand` on retryable outcomes and clear on success/edit/400/409/403; `executeStateChange` keeps the per-profile-and-action (`profileId` + `action`) key ref on 503; `useTestModelProfile` sends `params.path` only (no header, no body) | PASS |
| Model registry lists every profile field and bindings; secret reference only; no credential field | `profileColumns` (10 fields + state badge + actions), `bindingColumns`; `ModelProfileFormDialog` secret-reference text input with `aria-describedby` help, no `type="password"` | PASS |
| Create/edit profiles; name and state not editable; fallback choice from existing profiles plus "No fallback" | `ModelProfileFormDialog` read-only name in edit, no state field, fallback select excludes the edited profile; create omits an absent fallback, edit sends `null` when cleared | PASS |
| Activate/deactivate with keyboard-operable confirmation; dismiss sends nothing; 409 refreshes state; 403 leaves the state | `ConfirmDialog` (cancel/Escape through `Modal.onOpenChange`), `openConfirmation` triggers, `executeStateChange` outcome mapping, `onSettled` invalidation | PASS |
| Connectivity test shows healthy/unhealthy with the platform reason and test time, names the profile, no credential, changes no stored config | `runConnectivityTest` clears the previous result first, stores the `ModelProfileTestResult`, renders profile/status/reason/time; 403 → screen refusal, 400/404 → refusal banner, 503/network → retryable error with the same test | PASS |
| Bind/rebind from active profiles only; exactly one request per save; close without saving sends nothing; refusals keep the binding | `AgentBindingDialog` filters `state === 'active'`, save disabled with no active profile, single `mutateAsync` per submit, `buildAttempt` null when unchanged | PASS |
| Audit trail: platform list newest first with actor/action/target/outcome/timestamp/correlation id; filters passed to the read; inspect one entry; registry list with changed fields old → new; per-list failure isolation | `AuditTrailScreen.tsx`, `AuditFilters.tsx` (draft vs applied), `auditTrailQueries.ts` (`buildAuditQuery`, `toUtcIso`, `readTotalCount`), `AuditEntryDetailDialog.tsx` (404 → not found, 403 → refusal, error → retry) | PASS |
| Client wiring: `MODEL_REGISTRY_TMF_BASE`, `VITE_MODEL_REGISTRY_API_BASE_URL` with runtime-config override and empty/`/` = same-origin; `authFetch` keeps `Idempotency-Key` and merge-patch `Content-Type` | `clients.tsx:37,146-149`, `config.ts:94`, `App.tsx:47` (added to the `useMemo` dependency array) | PASS |
| Guarded dev proxy: `GALAXY_MODEL_REGISTRY_PROXY_TARGET`, https + `execute-api.us-east-2` host only, no userinfo/path/query/hash, invalid stops the dev server, not in the build, no raw echo | `vite.proxy.ts` (`resolveGuardedProxyTarget` shared with the event hub), `vite.config.ts:22,38-58`; env literal absent from `apps/studio/src` and `dist` | PASS |
| Sign-out clears the in-memory query cache (TM-2) | `SessionCacheReset.tsx` rendered in `AppInner` under `ClientsProvider`; clears only on `signedOut`, deps `[status, queryClient]` | PASS |
| A11Y-1 focus return within `apps/studio`; `packages/ui-kit` unchanged | `useDialogFocusReturn.ts` + `ConfirmDialog.tsx`; `packages/**` diff empty against `896ec001` | PASS |
| Seeded `admin` system role (TM-1) | `seed.py` calls `store.ensure_system_role("admin", ADMIN_ROLE_DESCRIPTION)`; `store.py` insert-or-scoped-UPDATE, parameterized; no new group/user/user-role | PASS |
| Deferred hosting lines (D8) | `web-hosting-stack.ts` prefix + Studio pick + runtime config; `model-registry-stack.ts` `apiEndpoint`; `galaxy.ts` wiring; stack test asserts six Studio paths | PASS |
| Contracts unchanged; generated clients unchanged and in sync | consumed-contract digests pinned and green; no contract/AsyncAPI delta vs `896ec001`; codegen byte-comparison test green | PASS |

## Standards and constraints checked at this digest

- **TypeScript strict, no `any`:** `npm run typecheck -w apps/studio` exits 0; no
  `: any` / `as any` / `<any>` in the change's sources (matches are comments).
- **Untrusted text / no HTML injection:** no `dangerouslySetInnerHTML`,
  `innerHTML`, `href={`, `src={}`, `window.open`, `eval(` or `new Function` in
  non-test Studio sources.
- **Tokens and secrets:** tokens in memory only; no `localStorage` in Studio
  sources; no `console.*` in non-test Studio sources; no credential-value control
  or value; the proxy env var is non-`VITE_` and absent from `src`/`dist`.
- **No new dependency / manifest change:** `package.json`, `package-lock.json`,
  `uv.lock`, `pyproject.toml`, `apps/studio/package.json` unchanged vs `896ec001`.
- **TMF630 / contracts:** generated clients only, merge-patch `Content-Type` on
  the three `PATCH` operations, `Idempotency-Key` via `params.header` on commands
  and absent on the connectivity test, collections `limit=200` with
  `X-Total-Count` footer, TMF `Error` rendered verbatim.
- **WCAG 2.2 AA:** labelled controls, `aria-invalid`/`aria-describedby`, `role="alert"`
  on refusal/error/access-refused, `aria-live="polite"` on connectivity,
  `role="status"` on `RouteLoading`, text-plus-icon status, axe checks per state.
- **No new AWS resource / cost:** additive forwarding lines on the existing
  distribution and runtime config; seed is a get-or-create insert/correction; no
  IAM, secret, origin, CSP entry or hourly charge added.
- **Maintainability:** thin screens with per-screen query modules and
  `admin-common` helpers; one navigation source; no `TODO`/`FIXME` in new files.
  Advisory CR-1..CR-4 remain.
- **Tests not weakened:** delivered Studio tests changed only by the new required
  `modelRegistry` client member; `test_seed.py`'s PM-role assertion scoping is
  covered by new exact-set and `admin`-row assertions; TH-1/TH-2 checked above.

## Checks performed (this checkout, at digest `9dcf30bd…`)

| Check | Command | Result |
|---|---|---|
| Evidence digest before review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest harden-studio-shell-and-admin` | `9dcf30bd…6c5d` (matches director) |
| Studio tests | `npm run test -w apps/studio` | PASS — 33 files, 766/766 passed, 0 failed, 0 skipped |
| Studio typecheck | `npm run typecheck -w apps/studio` | PASS (exit 0) |
| Studio lint | `npm run lint -w apps/studio` | PASS (exit 0) |
| Studio build | `npm run build -w apps/studio` | PASS — lazy chunks RoleDefinitions 8.56 kB, AuditTrail 11.97 kB, ModelRegistry 27.86 kB raw |
| Contract + integration + security suites | `uv run pytest tests/contract/test_studio_shell_and_admin.py tests/integration/test_studio_shell_and_admin.py tests/security/test_studio_shell_and_admin.py -q` | PASS — 34 passed (10/9/15; 9 delivered Powertools idempotency warnings) |
| Seed tests | `uv run --directory infra/lambda/seed pytest tests -q` | PASS — 21/21 |
| Infra web-hosting stack tests | `npm test --workspace @galaxy/infra -- --runInBand test/web-hosting-stack.test.ts` | PASS — 22/22 |
| Infra typecheck / lint | `npm run typecheck --workspace @galaxy/infra`; `npm run lint --workspace @galaxy/infra` | PASS (exit 0 each) |
| Python lint / types | `uv run ruff check infra/lambda/seed tests/…`; `uv run --directory infra/lambda/seed mypy src` | PASS — ruff "All checks passed", mypy "Success: no issues found in 5 source files" |
| OpenSpec strict validation | `npx openspec validate harden-studio-shell-and-admin --strict` | PASS |
| Traceability matrix check | script over `specs/studio/spec.md` vs `factory/test-report.md` | PASS — 12 requirements, 56 scenarios, 56 rows, 0 unmapped/failing |
| E2E spec compiles and is gated | `npx playwright test tests/e2e/studio-shell-and-admin.spec.ts --list` | PASS — 3 tests listed; runtime gated on `GALAXY_STUDIO_BASE_URL`/`GALAXY_E2E_USERNAME`/`GALAXY_E2E_PASSWORD` (unset) |
| Scope and changed-file checks | `git diff 896ec001..HEAD --name-only -- contracts services simulators agents packages docs/architecture docs/adr CHANGELOG.md package.json package-lock.json uv.lock pyproject.toml`; `git diff --name-only 896ec001..HEAD` grouped | PASS — empty for banned scope; branch touches only `apps/studio`, `docs/demo`, `docs/runbooks`, `infra`, `tests`, `openspec/changes/…`, board messages |
| Merged main delta review | `git diff 9ec87ce1..896ec001 --stat`; `git log … -- contracts/openapi/identity-access.yaml contracts/openapi/model-registry.yaml openspec/specs/studio packages apps/studio` | PASS — main touches orchestration only; no overlap with this change's scope or consumed contracts |
| TH-1 / TH-2 strictness | read the changed test bodies; ran both suites | PASS — no assertion weakened (see table above) |
| Prohibited constructs / TODO grep | `grep` over `apps/studio/src`, `vite.config.ts`, `vite.proxy.ts` | PASS — no prohibited construct in non-test sources; no `TODO`/`FIXME` in new files |
| Merged-main v12 evidence test | `uv run pytest tests/security/test_plan_item_sites.py -q -k v12` | FAIL (pre-existing main test hard-coded to `8e2f56b6`; outside this change's required suites — observation O-1) |
| Line coverage | ephemeral `@vitest/coverage-v8` measurement | SKIP — not independently re-measured here: coverage provider is not installed in the checkout and the ephemeral npx vitest cannot resolve `jsdom`. The report re-measured 93.26 % (7930/8503) at this digest; 8503 matches the coverage summary total; `apps/studio` is unchanged by the merge. |
| Evidence digest after review | same command as above | `9dcf30bd…6c5d` (unchanged) |

## Test-report claims checked at this digest

| Claim | Verification | Result |
|---|---|---|
| 766 Studio tests, 33 files | re-ran the suite | confirmed (766 passed) |
| 34 new Python tests (contract 10, integration 9, security 15) | re-ran the three suites | confirmed (34 passed) |
| 56/56 scenarios mapped, 0 unmapped, 0 failing | scenario-to-row script | confirmed |
| Seed 21/21, infra 22/22 | re-ran both | confirmed |
| Studio lint/typecheck/build green | re-ran all three | confirmed |
| TH-1 and TH-2 resolved, no production code changed | inspected `git show 5ef9632d --stat` and the two test diffs | confirmed — only two test files, the report and board messages |
| Coverage 93.26 % (7930/8503) re-measured on merged HEAD | could not re-measure in this checkout | not independently verified (SKIP); denominator matches |
| Gated e2e spec skipped cleanly | `--list` shows 3 tests; not executed | confirmed gated |
| No TDD exemptions or root-cause claims forwarded | test report records TH-1/TH-2 as resolved harness defects, OBS-1 advisory, no exemptions | confirmed |
| Suites non-vacuous | test bodies assert request bodies/headers/call counts, rendered server reason/message/correlation id, zero calls on gate misses, same-key retry equality, no-key connectivity, event envelope and resolution, closed-schema rejections, positive-control detectors | confirmed |

## What was done well

- One navigation source of truth shared by the shell and tests, with route guards
  using the same `ADMIN_ROLES` constant.
- Gate-first mounting makes "zero requests on a gate miss" structural.
- The idempotency lifecycle is per submission/confirmation with header-equality
  assertions across retries and a no-key connectivity call.
- Honest error rendering with no hard-coded server refusal text and an explicit
  non-JSON 200 guard naming the local-proxy path.
- The A11Y-1 fix is minimal and contained; `packages/ui-kit` untouched.
- The seed and infra changes are additive, idempotent and covered by stack tests.
- The TH-1/TH-2 fixes correctly re-scope the two base-pinned harness assertions
  to the branch merge-base without loosening what they check, and the test report
  documents both defects and their fixes.

## Advisory items (non-blocking)

- **CR-1** — stale header comment in `ModelRegistryScreen.tsx:26-28`
  (frontend-developer).
- **CR-2** — unused formatter exports and duplicated audit outcome tone
  (frontend-developer).
- **CR-3** — malformed numeric input serialises as `null` (frontend-developer).
- **CR-4** — TH-1 `_git` helper does not assert the git exit code
  (test-engineer).
- **O-1** — merged-main `tests/security/test_plan_item_sites.py` V-12 assertion
  hard-coded to `8e2f56b6` fails on any later branch that changes
  infra/apps/packages; outside this change's suites, owner is the merged
  change's test-engineer.

None of these changes observable behaviour, tests or security properties of this
change, so the verdict stands at PASS.

## Risks remaining

- **Coverage not re-measured in this review** (same environment limitation as the
  first review; the test report re-measured 93.26 % at this digest).
- **Gated Playwright suite not executed**; every scenario it covers has a
  passing component, contract, integration or security test.
- **Deploy-stage operator gates remain:** the dev release
  (`node scripts/release.mjs apply --target=dev`), running the seed task on dev,
  and the hosted-Studio swap verification after the deferred hosting lines
  release are recorded in `factory/deploy-report.md`, not verified here.
- **Merged-main V-12 evidence test fails on this branch** for reasons outside
  this change (O-1); it is not in this change's required suites but will need a
  fix from its owner before branch-wide security runs are clean.
- **Accepted residuals** R1/TM-3, R2, R3, R5 and R6 remain unchanged and recorded
  with owners in the threat model and runbook.
- **Advisory OBS-1** (coverage-instrumented isolated run of the delivered
  `adminNavigation` Users-and-groups test) remains with owner
  `frontend-developer`; the standard suite is green.
