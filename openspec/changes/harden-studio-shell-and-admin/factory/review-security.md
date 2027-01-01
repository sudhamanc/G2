# Security review — harden-studio-shell-and-admin

| Field | Value |
|---|---|
| Change | `harden-studio-shell-and-admin` (roadmap row 15) |
| Stage | `review-security` (`mode: code`, after tests pass; merged-checkout re-review) |
| Author | `security-reviewer` |
| Date | 2027-01-01 |
| Checkout | branch `change/harden-studio-shell-and-admin`, HEAD `5ef9632d` (implementation `807656bb`, merged onto `origin/main` `896ec001`; merge-base `896ec001`) |
| Implementation digest | `9dcf30bd9de3e71e04cbcdff0d8e4c7976431dcee753b236b7121559c26e6c5d` (verified identical before and after) |
| Test receipt | `0eb9322c-abb1-4802-8e07-535758e70814:1` |
| Validation run | `e0954ba5-bb89-49d9-8de6-93b7a20c2e30:1` |
| Previous review | digest `e42ecded2699b2b21b7ea775537e499b0437955b2ab37b4aa0dfde09aaafb534` (base `9ec87ce1`) |
| Verdict | **PASS** — no blocker or major findings; two advisory minors (F-1 test flake, F-2 test-harness fallback robustness) |

## 1. Scope reviewed

Re-reviewed the whole change on the merged, re-tested checkout at digest
`9dcf30bd…` against `factory/test-report.md` (updated), `factory/threat-model.md`
(§4 STRIDE, §5 common checks, §6 Galaxy checks, §8 residuals, §9 review-focus
V-1..V-18), `design.md`, `specs/studio/spec.md`, `proposal.md`, `tasks.md`,
`AGENTS.md` §7/§8.6, and the delivered diff relative to the branch merge-base
`896ec001` (`git diff $(git merge-base HEAD origin/main)..HEAD`).

This checkout includes the committed implementation (`807656bb`) plus the
test-harness commit (`5ef9632d`). Two things changed since the previous review at
`e42ecded`:

- **Main merged into the branch** (`origin/main` = `896ec001`). Verified main's
  merged delta (`9ec87ce1..896ec001`) touches only `contracts`, `docs`, `services`,
  `tests`, `.opencode`, `openspec`, `scripts` — **not** `infra/lib/identity-stack.ts`,
  `infra/lib/model-registry-stack.ts`, `infra/lib/web-hosting-stack.ts`,
  `services/identity-access`, `services/model-registry`, the identity-access or
  model-registry contracts, or `apps/studio`. Main's orchestration contract/service
  changes and `docs/adr/0053` therefore do not alter this change's security controls.
- **TH-1/TH-2 test-harness fixes** (test files only, no production code, see §2).

Changed-dir summary vs merge-base `896ec001` (no banned paths): `.opencode`, `apps`,
`docs`, `infra`, `openspec`, `tests`; untracked only two `.opencode` board messages.
Confirmed empty: `git diff --name-only <merge-base> -- contracts services simulators
agents packages docs/architecture docs/adr CHANGELOG.md package.json package-lock.json
uv.lock pyproject.toml`.

Out of scope and confirmed unchanged by the scope assertion: `contracts/**`,
`services/**`, `simulators/**`, `agents/**`, `packages/**`, `docs/architecture/**`,
`docs/adr/**`, `CHANGELOG.md`, `package.json`, `package-lock.json`, `uv.lock`,
`pyproject.toml`.

## 2. Merged-checkout harness review (TH-1 / TH-2)

The two test-file fixes were checked to confirm they do **not** weaken the
security suite and cannot be defeated by branch state.

- **TH-2 — `tests/security/test_studio_shell_and_admin.py` `_base_ref()`:** replaced
  the fixed `BASE_COMMIT = "9ec87ce1"` with `BASELINE_REFS = ("origin/main", "main")`
  and `git merge-base HEAD <ref>`. Scope and additive-diff assertions are otherwise
  unchanged: `_changed_paths()` = `git diff --name-only <base>` ∪
  `git ls-files --others --exclude-standard`; `_added_lines(path)` =
  `git diff --unified=0 <base> -- path` plus-lines. `_base_ref()` now returns the
  branch base (where this branch diverged from main), so main's own merged changes
  are not flagged as this change's edits.
  - **Scope still enforced:** `test_studio_security__files__no_change_outside_declared_scope`
    still asserts `assert changed, "the change diff must not be empty"` and the same
    banned prefixes (`contracts/`, `services/`, `simulators/`, `agents/`, `packages/`,
    `docs/architecture/`, `docs/adr/`) and banned names (`CHANGELOG.md`, `package.json`,
    `package-lock.json`, `uv.lock`, `pyproject.toml`). The additive-only infra/seed
    test (`test_studio_security__source__infra_additive_lines_only_and_no_new_csp_origin_iam_secret_or_resource`)
    keeps the same `_added_lines` allowlist/forbidden-regex and the explicit file-content
    assertions (`connect-src 'self' …`, `connect: [signIn]`, the model-registry prefix,
    Studio/Portal API picks, no `addBehavior`/`iam`/`Secret`/`new …Role` etc.).
  - **Cannot be bypassed by branch state:** the base is an ancestor of `origin/main`
    (verified: `origin/main` = `main` = merge-base = `896ec001`), which a branch author
    cannot move; moving a file out of the diff would require the change to already exist
    on `origin/main`. If the branch is merged into main, `merge-base == HEAD`, the diff is
    empty, and the `assert changed` guard fails loudly rather than passing vacuously.
    Main advancing with other merges keeps the merge-base at the divergence point, so this
    branch's out-of-scope changes still appear. The additive-only rules are applied to
    this branch's added lines relative to the base.
  - **Residual robustness note (F-2, advisory):** if *both* `origin/main` and `main` refs
    are absent, `_base_ref()` falls back to `"HEAD"`, which would make the committed diff
    empty (and untracked files could still make `changed` non-empty, letting the scope
    assertion pass on an untracked-only diff) and make `_added_lines` empty. This is an
    environment fallback, not something a branch contributor controls in the review/CI
    checkout; in this checkout both refs exist and the assertions are non-vacuous. A
    fail-loud guard (error if no main ref resolves) would remove the edge case.
- **TH-1 — `tests/contract/test_studio_shell_and_admin.py` digest guard:** now pins the
  SHA-256 of the Studio-consumed contracts (`openapi/identity-access.yaml`,
  `openapi/model-registry.yaml`, `asyncapi/model-registry.yaml`) and asserts no
  `contracts/**` delta versus the branch merge-base (changed files and untracked files),
  replacing the whole-set digest that broke on main's merged orchestration contract edit.
  The `CONTRACT_FILE_COUNT = 36` check is kept. This is at least as strong for this
  change's scope (it still proves the change made no contract edit) and no production
  assertion was weakened.

## 3. Review-focus verification (V-1..V-18) at this digest

All security source/diff assertions and the server-decision tests passed at
`9dcf30bd` (security suite 15/15). Delivered code is unchanged since the previous
review (`apps/studio`, `infra/seed`, `infra/lib/web-hosting-stack.ts` are not in
main's merged delta), so each control is re-confirmed against the current tree:

| Item | Control checked | Delivered evidence | Verified |
|---|---|---|---|
| V-1 | Gate isolation — `RoleGate` wraps each admin screen before any query hook; gate miss renders `AccessRefused`, zero requests, child never mounts | `<RoleGate roles={ADMIN_ROLES}>` at `RoleDefinitionsScreen.tsx:197`, `ModelRegistryScreen.tsx:730`, `AuditTrailScreen.tsx:328`; `RoleGate.tsx` imports no query/client/fetch | Yes |
| V-2 | Untrusted server text rendered as React text; no unsafe HTML/URL | No live `dangerouslySetInnerHTML`, `href={`, `src={}`, `window.open`, `eval(`, `new Function`, `innerHTML` (comments only); baseUrl rendered as text | Yes |
| V-3 | Tokens in memory; no storage/logging of tokens, claims, keys, bodies | No `localStorage`; `sessionStorage` only delivered `cognito.ts` (`VERIFIER_KEY`/`STATE_KEY`); no `console.*` in non-test sources; `AuthProvider`/`clients.tsx` memory-only | Yes |
| V-4 | No credential surface; secret reference only | No `type="password"`; no credential identifiers; `secretReference` plain `type="text"` with `autoComplete="off"` + help text; sentinel test asserts absence from responses/audit/events/logs | Yes |
| V-5 | Idempotency headers — key on 8 commands, absent on connectivity test; merge-patch on 3 PATCH | `params: { header: { 'Idempotency-Key': key } }` on create/patch/activate/deactivate/bind/rebind; `useTestModelProfile` sends no key and no body; merge-patch `Content-Type` on the PATCHes | Yes |
| V-6 | Error mapping and cache clearing | 403 paths `removeQueries` only where `query.queryKey[0] === 'admin'`; `expectList`/`expectRecord` throw on non-JSON 200; no hard-coded refusal literals; `RefusalBanner` `role="alert"` | Yes |
| V-7 | Client wiring | `MODEL_REGISTRY_TMF_BASE = '/tmf-api/modelRegistryManagement/v1'`; base URL env + runtime-config override; `authFetch` preserves `Idempotency-Key`/`Content-Type`, adds `Authorization` + `X-Correlation-Id`; empty = same-origin | Yes |
| V-8 | Dev proxy guard | `resolveGuardedProxyTarget` rejects `http:`, non-`execute-api.us-east-2.amazonaws.com` hosts/lookalikes, userinfo, path/query/hash, malformed; no raw echo; env non-`VITE_` read via `process.env` in `vite.config.ts` only; `secure: true`; no `rewrite`/`configure`/`console`; no proxy in `build`; executed via `node --experimental-strip-types` | Yes |
| V-9 | Query lifecycle | `staleTime: 0`, `refetchOnMount: 'always'`, no `refetchInterval`/`refetchOnWindowFocus`, `retry` off, invalidation in `onSettled` | Yes |
| V-10 | Role form | System role name read-only; `patch.name` only when `!role.isSystem`; no `isSystem` in body; blank-name rule only client rule | Yes |
| V-11 | Profile/binding form | `name`/`state` not in body; fallback `null` vs omitted; active-only binding choice; no credential control | Yes |
| V-12 | Audit screen | Filters via `params.query`, trimmed, UTC-converted with empties omitted; detail enabled only while open; per-list error isolation | Yes |
| V-13 | No client-side enforcement substitute | Server non-admin 403 (TMF Error + correlation id) with zero change/data on 17 admin operations; policy outage → 503 never 200 | Yes |
| V-14 | Deferred hosting (additive) | Only `modelRegistry` prefix/API pick/`VITE_MODEL_REGISTRY_API_BASE_URL: '/'`; Portal pick unchanged (3); `connect: [signIn]` and `connect-src 'self' …` unchanged; new behavior inherits `CACHING_DISABLED`/`ALL_VIEWER_EXCEPT_HOST_HEADER`/`HTTPS_ONLY`; no new origin/CSP/IAM/secret/resource; infra 22 tests pass | Yes |
| V-15 | Scans | `npm audit --omit=dev` root + Studio 0 vulnerabilities; no Python lockfile changed → `pip-audit` SKIP | Yes |
| V-16 | Tests (security coverage) | Security suite 15 tests pass at this digest; contract 10 + integration 9 + security 15 = 34 passed | Yes |
| V-17 | Seed task | `ensure_system_role('admin', …)` inserts `is_system=true` or converges via parameterized `UPDATE … WHERE name = %s AND is_system = false`; no new group/user/user-role/resource; seed 21 tests pass | Yes |
| V-18 | Sign-out cache reset | `SessionCacheReset` in `AppInner` below `AuthProvider`/`QueryClientProvider`, clears only on `signedOut`, deps `[status, queryClient]`, no storage, sole `queryClient.clear()` caller | Yes |

Threat-model mitigations (§4 STRIDE, §5 common checks, §6 Galaxy checks) and the
Galaxy-specific checks are unchanged and remain present: UI gate is an affordance
with Cedar fail-closed enforcement; secret references only; idempotency per
submission/principal; audit admin-only and append-only; dev proxy guarded and
dev-only; no new inbound callback/webhook/queue/DLQ/agent/MCP surface; IDOR/PM
scoping untouched; SSRF limited to the guarded dev proxy and delivered
SSRF-guarded probe.

## 4. Accepted residuals (not defects)

Recorded in `factory/threat-model.md` §8 and `docs/runbooks/studio-shell-and-admin.md`,
verified present — accepted for this change with owners:

| ID | Residual | Owner | Disposition |
|---|---|---|---|
| R1 / TM-3 | Non-admin authenticated reads of model-registry profiles/bindings (delivered `readModelRegistry` permit; Studio narrows UI only) | `solution-architect` | Accepted — spec-mandated reads; no credential value exposed |
| R2 | Revoking the `admin` Cognito group takes effect only with a new access token | `solution-architect` | Accepted — delivered platform property; Cedar remains enforcement; runbook says sign in again |
| R3 | Dev-proxy host guard accepts any `execute-api.us-east-2.amazonaws.com` subdomain | `technical-designer` (note) | Accepted — dev-only, loopback-bound, explicit env var, not in bundle |
| R4 | Dev-seed preconditions | `delivery-planner` + `devops-engineer` | Resolved by the additive seed (task 4.1) and runbook/demo preconditions |
| R5 | Direct API calls bypass CloudFront/WAF | platform property | Accepted — APIs enforce JWT + Cedar themselves |
| R6 | Platform/Cedar role names without a seeded `identity_role` row remain renamable by an admin | `solution-architect` | Recorded, not blocking — follow-up `identity-access` hardening |
| Follow-up | Delivered `ui-kit` `Modal`/`ConfirmAction` open no `Dialog.Trigger`, so focus return is implemented in `apps/studio` (A11Y-1) | ui-kit owners (Studio rows 16+) | Not scheduled here; `packages/ui-kit` unchanged |

## 5. Findings

| ID | Severity | Owner | File | Finding | Fix guidance |
|---|---|---|---|---|---|
| F-1 | minor (advisory, non-blocking) | `frontend-developer` | `apps/studio/src/test/adminNavigation.test.tsx:379` | Known flaky Studio test (`keeps the delivered Users and groups route and screen`, OBS-1 in the test report): jsdom's unimplemented `window.scrollTo` (TanStack Router scroll restoration) races route mount. Previously observed failing in 2 of 3 full parallel runs; at this digest both full Studio runs passed 766/766. No production or security code implicated. | Stub `window.scrollTo` in Studio test setup or disable scroll restoration in the test router so the route-mount assertion is deterministic. |
| F-2 | minor (advisory, non-blocking) | `test-engineer` | `tests/security/test_studio_shell_and_admin.py:_base_ref` | TH-2 `_base_ref()` falls back to `"HEAD"` when both `origin/main` and `main` refs are absent, which would make the committed scope diff empty (an untracked-only `changed` set could still pass `assert changed`) and `_added_lines` empty. Normal review/CI checkout has both refs (verified `origin/main` = `main` = merge-base = `896ec001`), so the assertions are non-vacuous here; not branch-state exploitable. | Fail loudly (raise/skip-fail) when no baseline main ref resolves, instead of returning `"HEAD"`, so the scope and additive checks cannot pass vacuously. |

No blocker or major findings.

## 6. Checks run in this checkout (digest `9dcf30bd…`)

| Check | Command | Result |
|---|---|---|
| Security + contract + integration suites | `uv run pytest tests/security/test_studio_shell_and_admin.py tests/contract/test_studio_shell_and_admin.py tests/integration/test_studio_shell_and_admin.py -q` | PASS (34 passed) |
| Dev seed tests | `uv run --directory infra/lambda/seed pytest tests -q` | PASS (21 passed) |
| Infra web-hosting tests | `npm test --workspace @galaxy/infra -- --runInBand test/web-hosting-stack.test.ts` | PASS (22 passed) |
| Studio Vitest suite (2 runs) | `npm run test -w apps/studio` | PASS (766/766 both runs) |
| Dependency audit (root) | `npm audit --omit=dev` | PASS (0 vulnerabilities) |
| Dependency audit (Studio) | `npm audit --omit=dev -w apps/studio` | PASS (0 vulnerabilities) |
| Python dependency audit | `uvx pip-audit` | SKIP — no Python lockfile/dependency manifest changed by this change |
| Secret pattern scan vs merge-base | added-line grep for `AKIA…`/`sk-…`/`ghp_…`/PEM keys | PASS (no matches) |
| Merge-base / scope check | `git merge-base HEAD origin/main`; `git diff --name-only <base> -- <banned paths>` | PASS (merge-base `896ec001`; empty) |
| Main-merge control check | `git diff --name-only 9ec87ce1 896ec001 -- <this change's security controls>` | PASS (empty — main merge does not touch this change's controls or Studio) |
| Invariant greps | `RoleGate` wrapping (3 screens), no live unsafe-HTML/storage/console in `apps/studio/src` | PASS (matches are comments/tests only) |
| Evidence digest (before) | `software-factory.mjs evidence digest harden-studio-shell-and-admin` | `9dcf30bd9de3e71e04cbcdff0d8e4c7976431dcee753b236b7121559c26e6c5d` |
| Evidence digest (after) | `software-factory.mjs evidence digest harden-studio-shell-and-admin` | `9dcf30bd9de3e71e04cbcdff0d8e4c7976431dcee753b236b7121559c26e6c5d` (unchanged) |

## 7. Verdict

**PASS.** At digest `9dcf30bd9de3e71e04cbcdff0d8e4c7976431dcee753b236b7121559c26e6c5d`
(test receipt `0eb9322c-abb1-4802-8e07-535758e70814:1`) the security suite, its source/diff
assertions and the server-decision tests pass; V-1..V-18 remain covered and the
threat-model mitigations are present. The TH-1/TH-2 harness changes did not weaken the
suite — the scope test still enforces the declared file list and banned paths/names, the
additive-only rules are unchanged, and the merge-base is the branch base (`origin/main`
`896ec001`), which branch state cannot move; main's merged changes do not touch this
change's security controls. Accepted residuals (R1/TM-3, R2, R3, R5, R6 and the ui-kit
Dialog.Trigger follow-up) are recorded with owners. The only findings are advisory
minors (F-1 flake, F-2 harness fallback), neither blocking.
