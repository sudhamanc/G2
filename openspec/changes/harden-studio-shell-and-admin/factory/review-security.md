# Security review — harden-studio-shell-and-admin

| Field | Value |
|---|---|
| Change | `harden-studio-shell-and-admin` (roadmap row 15) |
| Stage | `review-security` (`mode: code`, after tests pass) |
| Author | `security-reviewer` |
| Date | 2027-01-01 |
| Base | `9ec87ce1` (branch `change/harden-studio-shell-and-admin`) |
| Implementation digest | `e42ecded2699b2b21b7ea775537e499b0437955b2ab37b4aa0dfde09aaafb534` (verified identical before and after) |
| Test receipt | `a429dd3c-d203-401e-9728-7f763cf5e54e:1` |
| Validation run | `e0954ba5-bb89-49d9-8de6-93b7a20c2e30:1` |
| Verdict | **PASS** — no blocker or major findings; one advisory minor (flaky Studio test, F-1) |

## 1. Scope reviewed

Reviewed against `factory/threat-model.md` (§4 STRIDE, §5 common checks, §6 Galaxy checks, §8
residuals, §9 review-focus V-1..V-18), `design.md` (HLD Security/IAM, Dialog focus return,
Configuration, Detailed design), `specs/studio/spec.md` (delta), `proposal.md`, `tasks.md`,
`AGENTS.md` §7/§8.6, and the delivered diff against base `9ec87ce1`.

Changed files examined (declared scope):

- **Studio app (modified):** `apps/studio/README.md`, `apps/studio/src/App.tsx`,
  `apps/studio/src/lib/api/clients.tsx`, `apps/studio/src/lib/auth/config.ts`,
  `apps/studio/src/lib/roles.ts`, `apps/studio/src/router.tsx`,
  `apps/studio/src/routes/RootLayout.tsx`, `apps/studio/vite.config.ts`,
  `apps/studio/vite.proxy.ts`, and the three test-literal stubs
  (`auth.test.tsx`, `usersAndGroupsEditors.test.tsx`, `usersAndGroupsScreen.test.tsx`),
  `apps/studio/src/test/helpers.tsx`.
- **Studio app (new):** `components/{AdminScreenFrame,ConfirmDialog,RefusalBanner}.tsx`,
  `features/admin-common/**`, `features/role-definitions/**`, `features/model-registry/**`,
  `features/audit-trail/**`, `lib/a11y/useDialogFocusReturn.ts`,
  `lib/auth/SessionCacheReset.tsx`, `lib/navigation.ts`, `routes/RouteLoading.tsx`,
  and the new component tests under `apps/studio/src/test/**`.
- **Infra (additive):** `infra/lib/web-hosting-stack.ts`, `infra/lib/model-registry-stack.ts`,
  `infra/bin/galaxy.ts`, `infra/test/web-hosting-stack.test.ts`.
- **Dev seed (additive, TM-1):** `infra/lambda/seed/src/galaxy_seed/seed.py`,
  `store.py`, `infra/lambda/seed/tests/test_seed.py`.
- **Tests/docs:** `tests/security/test_studio_shell_and_admin.py`,
  `tests/contract/test_studio_shell_and_admin.py`,
  `tests/integration/test_studio_shell_and_admin.py`,
  `tests/e2e/studio-shell-and-admin.spec.ts`,
  `docs/demo/harden-studio-shell-and-admin.md`,
  `docs/runbooks/studio-shell-and-admin.md`, and the change artifacts under
  `openspec/changes/harden-studio-shell-and-admin/`.

Out of scope and confirmed unchanged by the scope assertion
(`test_studio_security__files__no_change_outside_declared_scope`): `contracts/**`,
`services/**`, `simulators/**`, `agents/**`, `packages/**`, `docs/architecture/**`,
`docs/adr/**`, `CHANGELOG.md`, `package.json`, `package-lock.json`, `uv.lock`,
`pyproject.toml`.

## 2. Method and independent evidence

Independently exercised in this checkout (not taken from the test report):

- Grepped the new/modified sources for forbidden constructs (`dangerouslySetInnerHTML`,
  `href={`, `src={`, `window.open`, `eval(`, `new Function`, `innerHTML`, `localStorage`,
  `sessionStorage`, `console.*`, `type="password"`, credential identifiers). Only comment
  prose and the delivered `cognito.ts` PKCE verifier/state matched.
- Read the security-relevant code directly: `RoleGate.tsx`, `vite.proxy.ts`, `vite.config.ts`,
  `SessionCacheReset.tsx`, `App.tsx`, `clients.tsx`, `modelRegistryQueries.ts` (connectivity
  hook), and the infra web-hosting behavior loop.
- Ran `tests/security/test_studio_shell_and_admin.py` → **15 passed**.
- Ran `infra/lambda/seed` pytest → **21 passed**.
- Ran `infra` `web-hosting-stack.test.ts` → **22 passed**.
- Ran the Studio Vitest suite. Security-relevant assertions all passed; one nondeterministic
  test-side failure observed (see F-1). The full suite passed `766/766` on one of three runs
  and failed on two, always on the same delivered-route test, never on a security assertion.
- Ran `npm audit --omit=dev` (root and `-w apps/studio`) → 0 vulnerabilities.
- Re-ran `evidence digest` before and after review → `e42ecded...` unchanged.

`uvx pip-audit` is **SKIP**: no Python dependency manifest or lockfile changed by this change
(confirmed by the diff scope and the security test's file-list assertion).

## 3. Review-focus verification (V-1..V-18)

| Item | Control checked | Delivered evidence | Verified |
|---|---|---|---|
| V-1 | Gate isolation — `RoleGate` wraps each admin screen before any query hook; gate miss renders `AccessRefused`, zero requests, child never mounts | `<RoleGate roles={ADMIN_ROLES}>` at `RoleDefinitionsScreen.tsx:197`, `ModelRegistryScreen.tsx:730`, `AuditTrailScreen.tsx:328`; `RoleGate.tsx` imports no query/client/fetch; component tests assert `rendered.calls` length 0 and no screen testid | Yes |
| V-2 | Untrusted server text rendered as React text; no unsafe HTML/URL | No live `dangerouslySetInnerHTML`, `href={`, `src={}`, `window.open`, `eval(`, `new Function`, `innerHTML` (comments only); `formatValue(profile.baseUrl)` renders baseUrl as text; `RefusalBanner` renders `{reason}`/`{message}`/`{correlationId}` as text | Yes |
| V-3 | Tokens in memory; no storage/logging of tokens, claims, keys, bodies | No `localStorage` in `src`; `sessionStorage` only in delivered `lib/auth/cognito.ts` for `VERIFIER_KEY`/`STATE_KEY`; no `console.*` in non-test sources; `AuthProvider`/`clients.tsx` memory-only; `getAccessToken` used by `authFetch` | Yes |
| V-4 | No credential surface; secret reference only, never a value | No `type="password"`; no `secretValue`/`credentialValue`/`apiKeyValue` identifiers; `ModelProfileFormDialog` has a plain `type="text"` `secretReference` input with `autoComplete="off"` + help text; table renders `formatValue(secretReference)`; sentinel test asserts credential absent from responses, audit, published events and logs | Yes |
| V-5 | Idempotency headers — key on all 8 commands, absent on connectivity test; merge-patch on 3 PATCH | `roleDefinitionsQueries.ts` and `modelRegistryQueries.ts` set `params: { header: { 'Idempotency-Key': key } }` on create/patch/activate/deactivate/bind/rebind and `Content-Type: application/merge-patch+json` on the PATCHes; `useTestModelProfile` sends **no** key and no body (`modelRegistryQueries.ts:240-255`); key minted by `crypto.randomUUID()`, not persisted or logged | Yes |
| V-6 | Error mapping and cache clearing | 403 paths `removeQueries` only where `query.queryKey[0] === 'admin'` (screens at `RoleDefinitionsScreen.tsx:73`, `ModelRegistryScreen.tsx:706`, `AuditTrailScreen.tsx:103`), never the delivered `identity` prefix; `expectList`/`expectRecord` guards throw on non-JSON 200; no hard-coded refusal literals; `RefusalBanner` `role="alert"` | Yes |
| V-7 | Client wiring | `MODEL_REGISTRY_TMF_BASE = '/tmf-api/modelRegistryManagement/v1'`; base URL from `modelRegistryApiBaseUrl` (env, overridden by runtime config), empty/`/` = same-origin; `authFetch` preserves `Idempotency-Key`/`Content-Type`, adds `Authorization: Bearer` + `X-Correlation-Id`; no hard-coded host in the bundle | Yes |
| V-8 | Dev proxy guard | `resolveGuardedProxyTarget` rejects `http:`, non-`execute-api.us-east-2.amazonaws.com` hosts/lookalikes, userinfo, path/query/hash, malformed input; never echoes raw target; unset/blank → null; `MODEL_REGISTRY_PROXY_TARGET_ENV` non-`VITE_`, read via `process.env` in `vite.config.ts` only, absent from `src`; `server.proxy` entry has `target`, `changeOrigin: true`, `secure: true`, no `rewrite`/`configure`/`console`; `build` has no proxy. Executed via `node --experimental-strip-types` in the security suite | Yes |
| V-9 | Query lifecycle | `staleTime: 0`, `refetchOnMount: 'always'`, no `refetchInterval`/`refetchOnWindowFocus`, `retry` off, mutations invalidate in `onSettled`; query files confirmed by grep and security test | Yes |
| V-10 | Role form | System role name read-only (`role-form-name-readonly`), `patch.name` set only when `!role.isSystem && trimmedName !== role.name`, `isSystem` never in create body, blank-name rule only client rule | Yes |
| V-11 | Profile/binding form | `name`/`state` not in create/update body; fallback picker excludes edited profile and offers "No fallback" (clearing sends `null` on update, omitted on create); bind/rebind lists active profiles only, save disabled when none, one request per save; closing sends nothing | Yes |
| V-12 | Audit screen | Filters sent via `params.query`, trimmed, UTC-converted with empties omitted; detail read `enabled: id !== null`; per-list error isolation (component tests) | Yes |
| V-13 | No client-side enforcement substitute | Server decides every admin read/command/test: non-admin 403 (TMF Error + correlation id) with zero row/table/event/provider-change on 17 admin operations; policy outage → 503 never 200 (fail closed) | Yes |
| V-14 | Deferred hosting (additive) | `PREFIX` adds only `modelRegistry: '/tmf-api/modelRegistryManagement/*'`; Studio `apis` pick adds only `modelRegistry`; Portal pick unchanged at three; Studio `runtimeConfig` adds `VITE_MODEL_REGISTRY_API_BASE_URL: '/'`; `connect: [signIn]` and `connect-src 'self' ${props.connect.join(' ')}` unchanged; behavior loop applies `CACHING_DISABLED`, `ALL_VIEWER_EXCEPT_HOST_HEADER`, `HTTPS_ONLY` to the new path; no new origin/CSP/IAM/secret/resource; `apiEndpoint` property + `galaxy.ts` wiring only; infra 22 tests pass | Yes |
| V-15 | Scans | `npm audit --omit=dev` root and Studio: 0 vulnerabilities; no Python lockfile changed → `pip-audit` SKIP (reason recorded) | Yes |
| V-16 | Tests (security coverage) | Security suite 15 tests cover non-admin 403 with no change/data, 503 fail-closed, credential sentinels, source walk (HTML/storage/logging/credential surface), `SessionCacheReset`, gate zero requests, executed proxy guard, additive infra diff, scope file-list | Yes |
| V-17 | Seed task | `seed.py` calls `store.ensure_system_role('admin', <canonical description>)`; `store.ensure_system_role` inserts `is_system=True` when absent and converges an existing non-system `admin` row with a single parameterized `UPDATE identity_role SET is_system = true, description = %s WHERE name = %s AND is_system = false`; no new Cognito group/user/user-role/resource/IAM/secret; seed tests 21 pass incl. `is_system`, idempotent re-run, existing-row correction | Yes |
| V-18 | Sign-out cache reset | `SessionCacheReset` rendered in `AppInner` below `AuthProvider` and `QueryClientProvider` (`App.tsx:30-34,63`), clears `queryClient.clear()` only when `status === 'signedOut'`, deps `[status, queryClient]`, no storage, sole `queryClient.clear()` caller; `sessionCache.test.tsx` passes | Yes |

## 4. Threat-model mitigations verified

Every STRIDE mitigation in `factory/threat-model.md` §4 that this change owns is present in the
delivered code:

- **Spoofing (S1–S5):** UI gate is an affordance; Cedar fail-closed is the enforcement; a 403
  clears cached admin data and applies no change; tokens in memory (no ambient cookie → no CSRF);
  dev proxy guarded and dev-only.
- **Tampering (T1–T9):** admin-only mutations enforced server-side; role PATCH allowlist and
  system-role rename refusal; `is_system=true` admin seed (T3/T9); profile PATCH closed schema;
  per-submission idempotency keys; additive forwarding prefix; audit row in the change transaction.
- **Information disclosure (I1–I8):** secret reference only, never a credential value in
  response/audit/event/log; React text nodes (no XSS); tokens in memory; query cache cleared on
  sign-out; `CACHING_DISABLED` on API behaviors; non-JSON 200 never rendered as data.
- **Denial of service (D1–D3):** bounded `limit=200` newest-first reads, no polling/live
  subscription, `retry: false`, manual retry only, bounded connectivity test.
- **Elevation (E1–E5):** gate + server 403 fail-closed; role records grant no permit alone;
  admin-only model-registry mutations/test; documented token-claim window; binding choice lists
  active profiles only.
- **Repudiation (R1–R3):** append-only audit rows (component-owned, read-only to Studio).

Galaxy-specific checks (§6): no inbound callback/webhook/queue/DLQ/agent/MCP surface added;
no customer-scoped (IDOR) route added; PM scoping unchanged; SSRF surface limited to the guarded
dev proxy and the delivered SSRF-guarded connectivity probe; mass assignment covered; no secrets
in durable step results, logs or events.

## 5. Accepted residuals (not defects)

Recorded in `factory/threat-model.md` §8 and `docs/runbooks/studio-shell-and-admin.md`, verified
present (the docs security test asserts them) — accepted for this change with owners:

| ID | Residual | Owner | Disposition |
|---|---|---|---|
| R1 / TM-3 | Non-admin authenticated reads of model-registry profiles/bindings (delivered `readModelRegistry` permit; Studio narrows UI only) | `solution-architect` | Accepted — spec-mandated authenticated reads; no credential value exposed |
| R2 | Revoking the `admin` Cognito group takes effect only with a new access token | `solution-architect` | Accepted — delivered platform property; Cedar remains the enforcement; runbook says sign in again |
| R3 | Dev-proxy host guard accepts any `execute-api.us-east-2.amazonaws.com` subdomain | `technical-designer` (note) | Accepted — dev-only, loopback-bound, explicit env var, not in the bundle |
| R4 | Dev-seed preconditions (no admin role row, no profiles/bindings) | `delivery-planner` + `devops-engineer` | Resolved by the additive seed (task 4.1) and runbook/demo preconditions |
| R5 | Direct API calls bypass CloudFront/WAF | platform property | Accepted — APIs enforce JWT + Cedar themselves; WAF is edge defense-in-depth |
| R6 | Platform/Cedar role names without a seeded `identity_role` row remain renamable by an admin | `solution-architect` | Recorded, not blocking — follow-up `identity-access` hardening in a later change |
| Follow-up | Delivered `ui-kit` `Modal`/`ConfirmAction` open no `Dialog.Trigger`, so focus return is implemented in `apps/studio` (A11Y-1) | ui-kit owners (Studio rows 16+) | Not scheduled here; `packages/ui-kit` unchanged |

## 6. Findings

| ID | Severity | Owner | File | Finding | Fix guidance |
|---|---|---|---|---|---|
| F-1 | minor (advisory, non-blocking) | `frontend-developer` | `apps/studio/src/test/adminNavigation.test.tsx:379` | Flaky Studio test: `studio__admin_navigation__delivered_routes > keeps the delivered Users and groups route and screen` fails nondeterministically in the full parallel `npm run test -w apps/studio` run (observed in 2 of 3 runs; passes in isolation and passed in 1 of 3 full runs). Cause: jsdom's unimplemented `window.scrollTo` (TanStack Router scroll restoration) races route mount (`Not implemented: window.scrollTo`). This is OBS-1 from the test report, now reproducible in the standard full run. No production or security code is implicated; every security assertion passes. | Stub `window.scrollTo` in the Studio test setup (or disable scroll restoration in the test router), so the route-mount assertion is deterministic. Not blocking; the required suite is otherwise green. |

No blocker or major findings. The security-relevant suites (security 15, seed 21, infra 22) are
deterministic and green; the Studio suite's only failure is the test-side flake above and never
touches a security assertion.

## 7. Checks run in this checkout

| Check | Command | Result |
|---|---|---|
| Security suite | `uv run pytest tests/security/test_studio_shell_and_admin.py -q` | PASS (15 passed) |
| Dev seed tests | `uv run --directory infra/lambda/seed pytest tests -q` | PASS (21 passed) |
| Infra web-hosting tests | `npm test --workspace @galaxy/infra -- --runInBand test/web-hosting-stack.test.ts` | PASS (22 passed) |
| Studio Vitest suite | `npm run test -w apps/studio` | PASS on re-run (766/766); one flaky failure observed in 2 of 3 runs (F-1, advisory) |
| Studio adminNavigation (isolated) | `npx vitest run src/test/adminNavigation.test.tsx` (workdir `apps/studio`) | PASS (18/18) |
| Dependency audit (root) | `npm audit --omit=dev` | PASS (0 vulnerabilities) |
| Dependency audit (Studio) | `npm audit --omit=dev -w apps/studio` | PASS (0 vulnerabilities) |
| Python dependency audit | `uvx pip-audit` | SKIP — no Python lockfile/dependency manifest changed by this change |
| Secret pattern scan on diff | added-line grep for credential patterns (`AKIA…`, `sk-…`, `ghp_…`, PEM keys) | PASS (no matches) |
| Evidence digest (before) | `software-factory.mjs evidence digest harden-studio-shell-and-admin` | `e42ecded2699b2b21b7ea775537e499b0437955b2ab37b4aa0dfde09aaafb534` |
| Evidence digest (after) | `software-factory.mjs evidence digest harden-studio-shell-and-admin` | `e42ecded2699b2b21b7ea775537e499b0437955b2ab37b4aa0dfde09aaafb534` (unchanged) |

## 8. Verdict

**PASS.** Every review-focus item V-1..V-18 is verified in the delivered code and tests; the
threat-model mitigations are present; the accepted residuals (R1/TM-3, R2, R3, R5, R6, plus the
`ui-kit` Dialog.Trigger follow-up for Studio rows 16+) are recorded with owners; no credential
value or field exists, the dev proxy is guarded and dev-only, the infra and seed changes are
additive and parameterized with no new origin/CSP/IAM/secret/resource, tokens stay in memory and
the query cache clears on sign-out. The only finding is an advisory test-side flake (F-1), which
does not block.
