# Code review: harden-studio-shell-and-admin

- **Verdict: PASS** (no blocker or major findings; three advisory items below)
- **Implementation digest reviewed:** `e42ecded2699b2b21b7ea775537e499b0437955b2ab37b4aa0dfde09aaafb534`
  — `evidence digest harden-studio-shell-and-admin` returned this value before the
  review began and again after it finished; it matches the digest handed to this
  stage.
- **Test receipt:** `testRun` `a429dd3c-d203-401e-9728-7f763cf5e54e:1`
  (validation run `e0954ba5-bb89-49d9-8de6-93b7a20c2e30:1`)
- **Run:** `441ef3c0-2383-47ef-ab99-4917284aa2c3`, attempt 1
- **Branch / base:** `change/harden-studio-shell-and-admin` at base `9ec87ce1`
- **Reviewed by:** code-reviewer; all checks run in this checkout.

## Scope reviewed

Every file the change touches (modified and untracked) was read:

- **Modified app files:** `apps/studio/src/App.tsx`,
  `src/lib/api/clients.tsx`, `src/lib/auth/config.ts`, `src/lib/roles.ts`,
  `src/router.tsx`, `src/routes/RootLayout.tsx`, `apps/studio/vite.config.ts`,
  `apps/studio/vite.proxy.ts`, `apps/studio/README.md`.
- **New app files:** `src/lib/navigation.ts`,
  `src/lib/auth/SessionCacheReset.tsx`, `src/lib/a11y/useDialogFocusReturn.ts`,
  `src/routes/RouteLoading.tsx`, `src/components/AdminScreenFrame.tsx`,
  `src/components/ConfirmDialog.tsx`, `src/components/RefusalBanner.tsx`,
  `src/features/admin-common/{adminCommand,adminQueryKeys,adminResponse,adminState}.ts`,
  `src/features/role-definitions/{RoleDefinitionsScreen.tsx,RoleFormDialog.tsx,roleDefinitionsQueries.ts}`,
  `src/features/model-registry/{ModelRegistryScreen.tsx,ModelProfileFormDialog.tsx,AgentBindingDialog.tsx,modelRegistryFormat.ts,modelRegistryQueries.ts}`,
  `src/features/audit-trail/{AuditTrailScreen.tsx,AuditFilters.tsx,AuditEntryDetailDialog.tsx,auditTrailFormat.ts,auditTrailQueries.ts}`.
- **Modified infra files (write-scope-granted tasks 4.1 / 4.2):**
  `infra/lambda/seed/src/galaxy_seed/seed.py`,
  `infra/lambda/seed/src/galaxy_seed/store.py`,
  `infra/lambda/seed/tests/test_seed.py`, `infra/lib/model-registry-stack.ts`,
  `infra/lib/web-hosting-stack.ts`, `infra/bin/galaxy.ts`,
  `infra/test/web-hosting-stack.test.ts`.
- **Tests:** the 12 Studio test files under `apps/studio/src/test/` (new and
  changed), `apps/studio/src/lib/navigation.test.ts`,
  `tests/{contract,integration,security}/test_studio_shell_and_admin.py`,
  `tests/e2e/studio-shell-and-admin.spec.ts`.
- **Docs:** `docs/demo/harden-studio-shell-and-admin.md`,
  `docs/runbooks/studio-shell-and-admin.md`.
- **Change records:** `proposal.md`, `specs/studio/spec.md`, `design.md`,
  `tasks.md`, `factory/threat-model.md`, `factory/test-report.md`.

Delivered tests modified by the change only receive the new required
`modelRegistry` client member (`auth.test.tsx`, `usersAndGroupsEditors.test.tsx`,
`usersAndGroupsScreen.test.tsx`); no delivered assertion was changed or
weakened. `packages/**`, `contracts/**`, `package.json`/lockfiles, `services/**`,
`simulators/**`, `agents/**` and `CHANGELOG.md` have an empty diff against
`9ec87ce1`. The modified `.opencode/agents/*.md` files in the working tree are
the factory permission sync (they grant this stage's allowed write and the
planner's task writes), not part of the change's code.

## Summary

The implementation matches the delta spec and the design (HLD + LLD) closely.
The Studio shell renders the Operations and Admin areas from one `NAV_AREAS`
source, filtered by `useRoles()` and `canSeeEntry`; `ADMIN_ROLES = [ROLES.admin]`
is the single gate for the navigation entries and the three routes. Each admin
route mounts its screen inside `<RoleGate roles={ADMIN_ROLES}>`, so a gate miss
renders the delivered `AccessRefused` naming `admin` and the gated child never
mounts — verified by component tests asserting zero recorded calls.

The three screens consume only delivered operations through the generated
clients: roles list/create/patch, profile list/create/patch/activate/deactivate/
test, binding list/create/patch, platform and registry audit lists plus the
audit detail read. Commands carry one `Idempotency-Key` per submission, reused on
a 503/network retry, cleared on success, edit and 400/409; the connectivity test
carries no key and no body; `PATCH` requests use `application/merge-patch+json`.
Error mapping is as designed: 403 → screen-level `AccessRefused` with the server
reason and correlation id and `removeQueries` on the `admin` prefix; 400/409 →
`RefusalBanner` (`role="alert"`) rendering the server reason, message and
correlation id verbatim with list refresh via `onSettled`; 503/network/non-JSON
200 → `ErrorState` with correlation id (null for network/non-JSON) and a Retry
that re-reads only the failed interface. List reads use `expectList`, the audit
detail uses `expectRecord`, `staleTime: 0`, `refetchOnMount: 'always'`, no
polling and no live subscription.

Secret references only: the profile form has no credential-value control, the
secret-reference field is a plain labelled text input with help text, and the
reference is rendered as text in the form and the table. System-role names are
read-only text with no input control; profile names are read-only in edit; there
is no state field. The A11Y-1 focus-return fix stays inside `apps/studio`
(`lib/a11y/useDialogFocusReturn.ts` plus the local `ConfirmDialog` on the
delivered `Modal`); `packages/ui-kit` is unchanged. The deferred hosting lines
are additive (six Studio forwarding paths, Studio `apis` pick, Studio runtime
config `VITE_MODEL_REGISTRY_API_BASE_URL: '/'`, `ModelRegistryStack.apiEndpoint`,
`galaxy.ts` wiring) with no new origin, CSP entry, IAM role, secret or resource.
The seed adds the `admin` `identity_role` row as a system role with one
parameterized converging `UPDATE` scoped to `name = %s AND is_system = false`
and no new group, user, user-role row, IAM or secret.

No blocker or major finding. Three advisory items (documentation drift, unused
speculative formatter exports, and a numeric-input serialisation nit) are listed
below and were posted to the board as non-actionable adviser messages.

## Findings

| Id | Severity | Disposition | Owner | File:line | Problem |
|---|---|---|---|---|---|
| CR-1 | minor | advisory | frontend-developer | `apps/studio/src/features/model-registry/ModelRegistryScreen.tsx:26-28` | Header comment still says activate/deactivate is wired through "the delivered `ConfirmAction`", but the screen uses the local `ConfirmDialog` (A11Y-1). |
| CR-2 | minor | advisory | frontend-developer | `apps/studio/src/features/model-registry/modelRegistryFormat.ts:37-39,48-51,64-66,72-76`; `apps/studio/src/features/audit-trail/auditTrailFormat.ts:30-33` | Unused exported helpers (`formatChangedField`, `formatList`, `auditOutcomeTone`, `profileStateTriggerTestId`, audit `formatList`) are called only by tests; `auditOutcomeTone` duplicates the inline tone mapping in `AuditTrailScreen.tsx:142` and `AuditEntryDetailDialog.tsx:86`. |
| CR-3 | nit | advisory | frontend-developer | `apps/studio/src/features/model-registry/ModelProfileFormDialog.tsx:68-72` | `parseNumeric` returns `Number(trimmed)` with no finite check, so a malformed timeout/max-tokens entry yields `NaN`, serialised as `null` in the JSON body instead of a client omission. |

### CR-1 — stale header comment in `ModelRegistryScreen.tsx` (minor, advisory)

**Problem.** The file header states the confirmations are wired through "the
delivered `ConfirmAction`" and "the delivered `ConfirmAction`" plus
`useTestModelProfile`; the implementation replaced `ConfirmAction` with the local
`ConfirmDialog` (as design › UI › Dialog focus return prescribes).

**Why it matters.** Maintainability: a reader of the screen's own contract
description would expect ui-kit `ConfirmAction` and could reintroduce the
focus-return gap, or look for a dependency that is not there.

**Suggested fix.** Update the header comment to name `ConfirmDialog` (local, on
the delivered `Modal`). No behavior change.

### CR-2 — unused formatter exports and duplicated audit outcome tone (minor, advisory)

**Problem.** `modelRegistryFormat.ts` exports `formatChangedField`, `formatList`,
`auditOutcomeTone` and `profileStateTriggerTestId`, and `auditTrailFormat.ts`
exports `formatList`, but no production module calls them — only the unit tests
in `modelRegistryDialogs.test.tsx` and `auditTrailScreen.test.tsx`. The audit
outcome tone (`outcome === 'success' ? 'success' : 'danger'`) is written inline
in `AuditTrailScreen.tsx:142` and again in `AuditEntryDetailDialog.tsx:86`
instead of using the helper whose documented purpose is exactly that mapping.

**Why it matters.** Dead code ships in the JS chunks and the tests that cover it
exercise unreferenced functions rather than screen behaviour; two sources of
truth for the outcome tone can drift.

**Suggested fix.** Either use `auditOutcomeTone` in the two audit screens and
delete the helpers with no consumer, or drop the unused exports and their unit
assertions. Note that `design.md` › Rendering conventions lists `formatValue` /
`formatChangedField` / `formatTimestamp` / `formatList` as the shared formatter
set, so the design owner may prefer to keep the names and actually use them on
the audit screens; the tone helper and the trigger-test-id helper are not in the
design and can go.

### CR-3 — malformed numeric timeout/max-tokens serialises as `null` (nit, advisory)

**Problem.** `parseNumeric` returns `Number(trimmed)`; for `"90s"` or `"ten"` it
returns `NaN`, and `JSON.stringify` turns `NaN` into `null`, so the request body
carries `timeoutSeconds: null` / `maxTokens: null` rather than being omitted or
rejected client-side.

**Why it matters.** Low: the platform still answers 400 naming the field, which
D9 requires to be rendered verbatim, so the user sees a refusal either way. The
body misstates the input, though, and no test covers the malformed case.

**Suggested fix.** Return `undefined` when `!Number.isFinite(value)` (treating a
malformed value like an empty one per design D9's "empty string → omitted"), or
keep `Number` and add a test that a malformed value is refused with the server
400. Advisory only.

## Correctness against the spec delta and the design

| Requirement / design decision | Verified in code | Result |
|---|---|---|
| Shell groups navigation into Operations and Admin areas; every entry opens its own address; admin entries only to `admin`; Orders/Umbrella/Fallout to order-operations or admin; Dead letter to event-operator or admin; Reference data and Users and groups to everyone | `lib/navigation.ts` `NAV_AREAS` + `canSeeEntry`; `RootLayout.tsx` renders both area groups with `nav-operations`/`nav-admin` and `nav-area-*`; `router.tsx` registers `/admin/roles`, `/admin/model-registry`, `/admin/audit` beside `/admin/users-and-groups` | PASS |
| Three admin screens usable only by platform admins; non-admin sees `AccessRefused` naming the role, no data, zero requests; 403 renders access refused with reason and correlation id; access change needs a new token | `<RoleGate roles={ADMIN_ROLES}>` wraps each screen (`RoleDefinitionsScreen.tsx:197`, `ModelRegistryScreen.tsx:730`, `AuditTrailScreen.tsx:328`); gate miss renders before any hook mounts; 403 paths set screen refusal and call `removeQueries` on the `admin` prefix | PASS |
| Loading, empty and retryable failure states; never an empty list in place of a failed read; failed read shows correlation id and a retry that re-reads the failed interface | `DataTable` receives `isLoading`/`error`/`onRetry`/`correlationId`; `listState` precedence error→loading→empty; `expectList`/`expectRecord` throw on non-JSON 200 with no correlation id; two independent lists on the audit screen | PASS |
| Role definitions: list, create, update; system role name read-only with no input control; blank name rejected before a request; minimal merge-patch diff; empty diff sends nothing; refusals leave the list unchanged | `RoleDefinitionsScreen.tsx`, `RoleFormDialog.tsx` (`validate`, `buildAttempt`, `isSameBody` key reuse), `roleDefinitionsQueries.ts` (`onSettled` invalidate) | PASS |
| Admin commands carry one `Idempotency-Key` per submission/confirmation, reused on retry; duplicate applies once; connectivity test sends no key | dialogs keep `PendingCommand` on retryable outcomes and clear on success/edit/400/409/403; `executeStateChange` keeps the per-`profileId|action` key ref on 503; `useTestModelProfile` sends `params.path` only (no header, no body) | PASS |
| Model registry lists every profile field and bindings; secret reference only; no credential field | `profileColumns` (10 fields + state badge + actions), `bindingColumns`; `ModelProfileFormDialog` secret-reference text input with `aria-describedby` help, no `type="password"` | PASS |
| Create/edit profiles; name and state not editable; fallback choice from existing profiles plus "No fallback" | `ModelProfileFormDialog` read-only name in edit, no state field, fallback select excludes the edited profile; create omits an absent fallback, edit sends `null` when cleared | PASS |
| Activate/deactivate with keyboard-operable confirmation; dismiss sends nothing; 409 refreshes state; 403 leaves the state | `ConfirmDialog` (cancel/Escape through `Modal.onOpenChange`), `openConfirmation` triggers, `executeStateChange` outcome mapping, `onSettled` invalidation | PASS |
| Connectivity test shows healthy/unhealthy with the platform reason and test time, names the profile, no credential, changes no stored config | `runConnectivityTest` clears the previous result first, stores the `ModelProfileTestResult`, renders profile/status/reason/time; 403 → screen refusal, 400/404 → refusal banner, 503/network → retryable error with the same test | PASS |
| Bind/rebind from active profiles only; exactly one request per save; close without saving sends nothing; refusals keep the binding | `AgentBindingDialog` filters `state === 'active'`, save disabled with no active profile, single `mutateAsync` per submit, `buildAttempt` null when unchanged | PASS |
| Audit trail: platform list newest first with actor/action/target/outcome/timestamp/correlation id; filters passed to the read; inspect one entry; registry list with changed fields old → new; per-list failure isolation | `AuditTrailScreen.tsx`, `AuditFilters.tsx` (draft vs applied), `auditTrailQueries.ts` (`buildAuditQuery`, `toUtcIso`, `readTotalCount`), `AuditEntryDetailDialog.tsx` (404 → not found, 403 → refusal, error → retry) | PASS |
| Client wiring: `MODEL_REGISTRY_TMF_BASE`, `VITE_MODEL_REGISTRY_API_BASE_URL` with runtime-config override and empty/`/` = same-origin; `authFetch` keeps `Idempotency-Key` and merge-patch `Content-Type` | `clients.tsx:37,146-149`, `config.ts:94`, `App.tsx:47` (added to the `useMemo` dependency array) | PASS |
| Guarded dev proxy: `GALAXY_MODEL_REGISTRY_PROXY_TARGET`, https + `execute-api.us-east-2` host only, no userinfo/path/query/hash, invalid stops the dev server, not in the build, no raw echo | `vite.proxy.ts` (`resolveGuardedProxyTarget` shared with the event hub), `vite.config.ts:22,38-58`; env literal absent from `apps/studio/src` and `dist` | PASS |
| Sign-out clears the in-memory query cache (TM-2) | `SessionCacheReset.tsx` rendered in `AppInner` under `ClientsProvider`; clears only on `signedOut`, deps `[status, queryClient]` | PASS |
| A11Y-1 focus return within `apps/studio`; `packages/ui-kit` unchanged | `useDialogFocusReturn.ts` + `ConfirmDialog.tsx`; `packages/**` diff is empty | PASS |
| Seeded `admin` system role (TM-1) | `seed.py` calls `store.ensure_system_role("admin", ADMIN_ROLE_DESCRIPTION)`; `store.py` insert-or-scoped-UPDATE, parameterized; no new group/user/user-role | PASS |
| Deferred hosting lines (D8) | `web-hosting-stack.ts` prefix + Studio pick + runtime config; `model-registry-stack.ts` `apiEndpoint`; `galaxy.ts` wiring; stack test asserts six Studio paths | PASS |
| Contracts unchanged; generated clients unchanged and in sync | `contracts/**` diff empty; contract digest guard and codegen byte-comparison test pass | PASS |

## Standards and constraints checked

- **TypeScript strict, no `any`:** `npm run typecheck -w apps/studio` exits 0; grep
  finds no `: any` / `as any` / `<any>` in the change's sources (the matches
  found are prose in comments).
- **Untrusted text / no HTML injection:** no `dangerouslySetInnerHTML`,
  `dangerously`, `innerHTML`, `href={`, `src={`, `window.open`, `eval(` or
  `new Function` in non-test Studio sources; every server string is a JSX text
  child or `<code>`; `baseUrl` rendered with `formatValue` as text.
- **Tokens and secrets:** tokens stay in memory (delivered `AuthProvider`);
  `localStorage` appears nowhere in Studio sources; `sessionStorage` only in the
  delivered `lib/auth/cognito.ts` PKCE verifier/state; no `console.*` in
  non-test Studio sources; no credential-value control or value anywhere; the
  proxy target env var is non-`VITE_` and absent from `src`/`dist`.
- **No new dependency / manifest change:** `package.json`,
  `package-lock.json`, `apps/studio/package.json` unchanged; no new workspace
  package.
- **TMF630 / contracts:** generated clients only, `params.path`/`params.query`,
  merge-patch `Content-Type` on the three `PATCH` operations, `Idempotency-Key`
  via `params.header` on commands and absent on the connectivity test,
  collections `limit=200` with `X-Total-Count` footer text, TMF `Error` rendered
  verbatim.
- **WCAG 2.2 AA:** labelled controls, `aria-invalid`/`aria-describedby` on the
  invalid role-name input, `role="alert"` on refusal/error/access-refused,
  `aria-live="polite"` on the connectivity region, `role="status"` on
  `RouteLoading`, status conveyed by `StatusBadge` label + icon and by text for
  the system-role cell, axe checks over every screen state and open dialog.
- **No new AWS resource / cost:** additive forwarding lines on the existing
  distribution and runtime config; seed is a get-or-create insert/correction; no
  IAM, secret, origin, CSP entry or hourly charge added; tags unchanged.
- **Maintainability:** thin screens delegating to per-screen query modules,
  shared `admin-common` helpers, a single navigation source, no `TODO`/`FIXME`
  in the new files. Advisory CR-1/CR-2/CR-3 remain.
- **Tests not weakened:** delivered Studio tests changed only by the new required
  `modelRegistry` client member; `test_seed.py`'s PM-role assertion was scoped
  from an exact-set check to a per-role check because the seed now adds the
  `admin` role, and new tests assert the exact role set (`{"customerProjectManager",
  "admin"}`) and the `admin` row explicitly — no coverage was lost.

## Checks performed (this checkout)

| Check | Command | Result |
|---|---|---|
| Evidence digest before review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest harden-studio-shell-and-admin` | `e42ecded…b534` (matches director) |
| Studio tests | `npm run test -w apps/studio` | PASS — 33 files, 766/766 passed, 0 failed, 0 skipped |
| Studio typecheck | `npm run typecheck -w apps/studio` | PASS (exit 0) |
| Studio lint | `npm run lint -w apps/studio` | PASS (exit 0) |
| Studio build | `npm run build -w apps/studio` | PASS — lazy admin chunks: RoleDefinitions 8.56 kB, AuditTrail 11.97 kB, ModelRegistry 27.86 kB raw |
| Contract + integration + security suites | `uv run pytest tests/contract/test_studio_shell_and_admin.py tests/integration/test_studio_shell_and_admin.py tests/security/test_studio_shell_and_admin.py -q` | PASS — 34 passed (9 warnings, all from the delivered Powertools idempotency logger) |
| Seed tests | `uv run --directory infra/lambda/seed pytest tests -q` | PASS — 21/21 |
| Infra web-hosting stack tests | `npm test --workspace @galaxy/infra -- --runInBand test/web-hosting-stack.test.ts` | PASS — 22/22 |
| Infra typecheck / lint | `npm run typecheck --workspace @galaxy/infra`; `npm run lint --workspace @galaxy/infra` | PASS (exit 0 each) |
| Python lint / types on touched files | `uv run ruff check infra/lambda/seed tests/…`; `uv run --directory infra/lambda/seed mypy src` | PASS — ruff "All checks passed", mypy "Success: no issues found in 5 source files" |
| OpenSpec strict validation | `npx openspec validate harden-studio-shell-and-admin --strict` | PASS |
| Traceability matrix check | script over `specs/studio/spec.md` vs `factory/test-report.md` | PASS — 12 requirements, 56 scenarios, 56 rows, 0 unmapped/failing |
| E2E spec compiles and is gated | `npx playwright test tests/e2e/studio-shell-and-admin.spec.ts --list` | PASS — 3 tests listed; runtime gated on `GALAXY_STUDIO_BASE_URL`/`GALAXY_E2E_USERNAME`/`GALAXY_E2E_PASSWORD` (not set here) |
| Prohibited constructs / scope grep | `grep` over `apps/studio/src`, `vite.config.ts`, `vite.proxy.ts`; `git diff --name-only 9ec87ce1 -- packages package.json package-lock.json contracts apps/studio/package.json` | PASS — none found; empty diff for packages/contracts/manifests |
| Line coverage | ephemeral `@vitest/coverage-v8` measurement | SKIP — could not be re-measured here: the coverage provider is not installed in the checkout and the ephemeral npx vitest cannot resolve `jsdom`; the report's denominator (8503 lines) matches the coverage summary's total but the 93.26 % figure was not independently reproduced (see Risks) |
| Evidence digest after review | same command as above | `e42ecded…b534` (unchanged) |

## Test-report claims checked

| Claim | Verification | Result |
|---|---|---|
| 766 Studio tests, 33 files | re-ran the suite | confirmed (766 passed) |
| 34 new Python tests (contract 10, integration 9, security 15) | re-ran the three suites | confirmed (34 passed) |
| 56/56 scenarios mapped, 0 unmapped, 0 failing | scenario-to-row script | confirmed |
| Seed 21/21, infra 22/22 | re-ran both | confirmed |
| Studio lint/typecheck/build green | re-ran all three | confirmed |
| Coverage 93.26 % on `apps/studio` | attempted, could not reproduce in-checkout | not independently verified (SKIP) |
| Gated e2e spec skipped cleanly | `--list` shows 3 tests; not executed | confirmed gated |
| No TDD exemptions or root-cause claims forwarded | test report contains none; only advisory OBS-1 (a coverage-instrumented isolated-run timing flake of the delivered `adminNavigation` Users-and-groups test) | confirmed; OBS-1 is advisory and its owner is `frontend-developer` |
| Suites non-vacuous | read the test bodies: assertions on request bodies/headers/call counts, rendered server reason/message/correlation id, zero-call gate misses, same-key retry equality, no-key connectivity test, event envelope shape and resolution, closed-schema rejections, positive-control detectors in the static scans, additive-diff checks against base including untracked files | confirmed |

## What was done well

- One navigation source of truth reused by the shell and readable by tests; the
  route guards use the same `ADMIN_ROLES` constant, so nav and guard cannot drift.
- Gate-first mounting: the screens' query hooks live below `RoleGate`, which
  makes "zero requests on a gate miss" structurally true rather than a test-only
  promise.
- The idempotency lifecycle is genuinely per submission/confirmation: the same
  key is re-sent on Retry with the same body, an edit clears it, a 400/409 clears
  it, and the connectivity test carries no key and no body; the tests assert the
  header equality across attempts.
- Honest error rendering: no hard-coded server refusal text; the screens render
  the TMF `reason`, `message` and `X-Correlation-Id` they receive, and the
  non-JSON 200 SPA fallback is rejected by `expectList`/`expectRecord` with a
  message that names the local-proxy path.
- The A11Y-1 fix is minimal and contained (`useDialogFocusReturn` +
  `ConfirmDialog`), leaves `packages/ui-kit` untouched, keeps the delivered
  confirm copy/test ids, and has a red-to-green keyboard/focus test.
- The seed change is additive, idempotent and parameterized, and converges an
  existing non-system `admin` row with one scoped statement; the infra lines are
  strictly additive and covered by stack tests.
- The static security assertions carry positive controls and the infra diff
  assertion includes untracked files, so the scans are not vacuous.

## Advisory items (non-blocking, posted to the board)

- **CR-1** — stale header comment in `ModelRegistryScreen.tsx:26-28`
  (frontend-developer). Board message `m-5902`.
- **CR-2** — unused formatter exports and duplicated audit outcome tone
  (frontend-developer). Board message `m-5903`.
- **CR-3** — malformed numeric input serialises as `null`
  (frontend-developer). Board message `m-5904`.

The test-engineer's review request `m-5882` was acknowledged and answered in
thread (`m-5905`) and marked fixed for its raiser to close; no board challenge
was raised because there is no blocker or major finding.

None of these changes observable behaviour, tests or security properties, so the
verdict stands at PASS; the director may carry them as advisory notes for the
frontend owner.

## Risks remaining

- **Coverage not re-measured in this review.** The reported 93.26 % line coverage
  (7930/8503) could not be independently reproduced here because the coverage
  provider is not part of the checkout and the ephemeral npx vitest cannot resolve
  `jsdom`. The denominator matches and every changed source file has direct
  behaviour tests, so the risk is low, but the number itself rests on the
  test-engineer's measurement.
- **Gated Playwright suite not executed.** The three e2e tests compile and list,
  but the env-gated run against a live Studio has not been performed in this
  checkout; every scenario they cover has a passing component, contract,
  integration or security test.
- **Deploy-stage operator gates remain:** the dev release
  (`node scripts/release.mjs apply --target=dev`), running the seed task on dev,
  and the hosted-Studio swap verification after the deferred hosting lines
  release are recorded in `factory/deploy-report.md`, not verified here.
- **Accepted residuals** R1/TM-3 (non-admin authenticated reads of model-registry
  configuration), R2 (revoked `admin` claim effective on the next token), R3
  (dev-proxy host guard accepts any `execute-api.us-east-2` host), R5 (direct API
  calls bypass CloudFront/WAF) and R6 (platform/Cedar role names without a seeded
  row remain renamable) are unchanged and recorded with owners in the threat
  model and runbook.
- **Advisory OBS-1** (coverage-instrumented isolated run of the delivered
  `adminNavigation` Users-and-groups test flaking on `window.scrollTo`) remains
  with owner `frontend-developer`; it does not affect the standard suite.
