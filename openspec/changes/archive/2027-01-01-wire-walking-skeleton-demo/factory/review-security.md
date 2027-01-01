# Security review — wire-walking-skeleton-demo

- **Stage:** review-security (mode `code`, after tests pass) · **Run:** 54a50574-4230-4713-878c-b6882d7517d0 (round 2; round 1 was run `11314cc7-…`, content PASS, record BLOCKED on digest) · **Attempt:** 1
- **Verdict on the shipped implementation: PASS** — 0 blocker, 0 major, 2 minor advisories (advisory disposition, non-blocking). **Recordable** at the current receipt (§2): the checkout digest equals the assigned digest and the test receipt's digest before and after this review.
- **Assigned digest (= test receipt = checkout snapshot at review start and end):** `cb4b43e54ef294bf623e72967d85f6b9ed2dc2aab90f6d396372309ac8aa89e9`
- **Checkout snapshot digest at review start and end:** `cb4b43e54ef294bf623e72967d85f6b9ed2dc2aab90f6d396372309ac8aa89e9` (identical before and after every check; see §2)
- **Feature digest (files in row 9 Writes + files differing from the integration base):** `d8f999673ab089714bedc316645ac40947dbc0a556217bbba2551080eea15b6e` — identical to the current test receipt's `feature` value
- **testRun:** `76e2644e-b374-456b-9258-6779c76c1c71:1` · **validationRun:** `189c06b8-4668-460f-8fb1-4f6fec870c32:1`
- **Inputs reviewed:** `factory/threat-model.md`; `design.md` (HLD Security, Failure recovery, NFRs; Detailed design Contracts, Integration, UI, Security and IAM, Configuration, Error model, Test design hooks); `proposal.md`; `specs/studio/spec.md`; `tasks.md`; `factory/test-report.md` (updated); `factory/review-code.md`; `factory/log.md`; AGENTS.md §2.4/§2.5/§7/§8.6; ADR-0047/0048; `docs/demo/wire-walking-skeleton-demo.md` (updated); `docs/runbooks/walking-skeleton-demo.md` (updated); board thread m-5358 (test-engineer `review-request`; no open threads addressed to security-reviewer); the full diff and the new files.
- **Files read against the diff:** `apps/studio/src/{App.tsx, router.tsx, routes/RootLayout.tsx, lib/api/clients.tsx, lib/auth/config.ts, lib/roles.ts, lib/api/errors.ts, components/RoleGate.tsx}`, `apps/studio/vite.config.ts`, `apps/studio/vite.proxy.ts`, `apps/studio/src/features/order-operations/{DeadLetterScreen.tsx, deadLetterFormat.ts, deadLetterQueries.ts}`, the six Studio test files, `scripts/demo-walking-skeleton.py` (4922 lines, key paths read), `tests/conftest.py`, `tests/security/test_walking_skeleton_demo.py`, `tests/integration/test_walking_skeleton_demo.py`, `tests/contract/test_walking_skeleton_demo.py`, `tests/e2e/walking-skeleton-demo.spec.ts`, delivered `services/event-hub/src/event_hub/dead_letters.py`, `infra/lib/event-hub-stack.ts`, `infra/lib/identity-stack.ts`, `infra/lib/web-hosting-stack.ts`, `contracts/openapi/event-hub.yaml`, `packages/api-clients/src/generated/event-hub.ts`.

---

## 1. Verdict summary

The shipped change implements every security mitigation the threat model requires, and the two most exposed surfaces (the Studio dead-letter view and the operator demo script) are fail-closed, least-privilege and independently pinned by substantive tests:

- **Studio view** — `RoleGate` over `eventOperator`/`admin` with the content (and every hook) unmounted on a miss: the refusal cases assert **zero** event-hub calls (component and route-level tests). A missing `VITE_EVENT_HUB_API_BASE_URL` builds `eventHub: null` and renders the notice with **zero** reads. Untrusted bodies render as a React text node in `<pre>` (`DeadLetterScreen.tsx:419-424`); no `dangerouslySetInnerHTML`/`innerHTML`, no browser storage, no `console`, no hand-written `fetch`, `messageId` travels only as the generated client's `params.path.id` (openapi-fetch encodes path params — `node_modules/openapi-fetch/dist/index.mjs:458`), and the hostile-parameter cases are pinned at the hook and screen level. The server's Cedar policy (`infra/lib/event-hub-stack.ts:104-112,181-185`) grants the three dead-letter actions to `eventOperator` only; `admin` rides `adminFullAccess`; `orderOperations` is not granted; the redrive handler still requires `Idempotency-Key` and writes `event_redrive_audit` (`services/event-hub/src/event_hub/dead_letters.py:413,97,422-424`).
- **Dev-only Vite proxy** — loopback-bound dev server, non-`VITE_` target env read with `process.env` in the config only (absent from `apps/studio/src`), target guard rejected at config load for non-https, userinfo, path/query/hash, lookalike/non-execute-api hosts (fail fast, no fallback), `strictPort`, no `rewrite`/`configure`, no CORS, no header logging, not in the build. `vite.proxy.ts:30-54`, `vite.config.ts:12,23-36`.
- **Demo script** — URL guard refuses non-https, non-`us-east-2` execute-api hosts, lookalikes, loopback/private/metadata hosts and userinfo (`demo-walking-skeleton.py:522-555`); ADV-1 (m-5307) is **fixed**: `--allow-url` now accepts only loopback hosts over https without userinfo (`522-549`, tests `allow_url_accepts_only_loopback_https` / `allow_url_refuses_http_userinfo_and_non_loopback` / `allow_url_override_does_not_widen_to_execute_api`). Secrets are read in memory only; `_safe_body` returns TMF `code/reason/message` or key names only (`689-718`); callback-hmac is `describe_secret`-only (`1212-1227`, AST assertion + fake-AWS test); `create_secret` is limited to the registry-namespace api-key (`1181-1209`); the CPQ template write is one `UpdateItem` with a constant two-path `UpdateExpression` on one key, restored after the refusal leg and in `finally` (`129-132`, `1677-1689`, `4480-4599`); the DLQ seed body carries ids/states only and passes `assert_no_secrets` (with a planted-secret mutation proving the guard fires); the redrive POST carries an `Idempotency-Key`, **no body**, and the same key replays the original 200 (`4396-4463`).
- **No agent/MCP surface** exists in this change (§2.5 checks are N/A). **No infra change** (`infra/**` untouched), so cdk-nag is N/A for this change.
- **Three threat-model advisories verified fixed** in the shipped code and tests: ADV-1 (m-5307) above; ADV-2 (m-5308) hostile `messageId` pinned by `deadLetterQueries.test.tsx` (`it.each(['../x','a/b','%2F','a?b','a#b'])`) and `deadLetterScreen.test.tsx` `studio__dead_letter_detail__hostile_message_id`; ADV-3 (m-5309) callback-hmac describe-only in the script, the security test (`callback_hmac_is_described_only`, `callback_hmac_source_never_reads_the_secret`) and runbook §4.

Two minor advisories remain (A-1, A-2 below); neither is a defect in shipped behavior.

---

## 2. Evidence and digest verification (round 2 — recordable PASS)

| Item | Value |
|---|---|
| Assigned digest = checkout snapshot digest before review | `cb4b43e54ef294bf623e72967d85f6b9ed2dc2aab90f6d396372309ac8aa89e9` |
| Checkout snapshot digest after every check | `cb4b43e54ef294bf623e72967d85f6b9ed2dc2aab90f6d396372309ac8aa89e9` (identical) |
| Test receipt (`76e2644e-b374-456b-9258-6779c76c1c71:1`, PASS) digest | `cb4b43e54ef294bf623e72967d85f6b9ed2dc2aab90f6d396372309ac8aa89e9` (equal to the checkout digest) |
| Feature digest now vs. test receipt `feature` | `d8f999673ab089714bedc316645ac40947dbc0a556217bbba2551080eea15b6e` = `d8f99967…` (identical) |
| Files changed vs. integration base outside row 9 Writes | none (`changed vs base: []`) |
| Implementation file set size | 2802 hashed files, unchanged since round 1 |

**Round-1 history (resolved).** Round 1 was BLOCKED solely on evidence mechanics, not on a finding. At that time the assigned digest was `6e2dca7551a47f2da75673b7414904d79ee6c11dd31e20ebacd163ed3d960b59` (test receipt `8540cd32-…:1`) while the checkout snapshot was `6655f427801f0dd1ef1855d1fa83306278117739cba26960c8fc8f25736d6cd3`, because the coordinator had fast-forwarded the worktree to `main` (`ac0f258c`, with `d2dbf008`) after the receipt and the dispatch, changing only two `docs/roadmap/*.md` files that the snapshot hash includes (recomputing with their pre-merge content reproduced `6e2dca75…` exactly; the feature digest `819bccfd…` was unchanged).

**What happened next.** After round 1 the follow-ups applied review advisories and refreshed the record: the documented PASS-name count in `docs/demo/wire-walking-skeleton-demo.md` (R-1: 129 → 139, with the re-measured output blocks), the budget-test docstring in `tests/integration/test_walking_skeleton_demo.py` (R-2: docstring only, line offsets +2, assertion `second_count <= 90` unchanged), the `--dry-run` outputs-file requirement in both docs (R-3), and `factory/test-report.md` (stale digest line removed, R-6 conftest collection delta measured, R-8 warning note). A fresh test receipt was then recorded at the current snapshot: `76e2644e-…:1` PASS with digest `cb4b43e5…` and `feature` `d8f99967…` (validationRun `189c06b8-…:1`).

**Round-2 verification.** `evidence digest` returns `cb4b43e5…` both before and after every check in this run; it equals the assigned digest and the latest PASS test receipt's digest; the current feature digest equals the receipt's `feature` value and nothing outside row 9 Writes differs from the integration base. The review is therefore **recordable as PASS** with digest `cb4b43e5…` and testRun `76e2644e-…:1`. No implementation file changed in this round (see §2.1 for the exact delta).

### 2.1 Delta since round 1 (docs, a test docstring and the test report only)

Only three hashed files changed since round 1 (file mtimes; the hashed file count is still 2802 and the modified/untracked file set is otherwise identical — no new implementation file). `factory/test-report.md` also changed but is under `openspec/changes`, which the snapshot hash excludes.

| File | Change | Security effect |
|---|---|---|
| `tests/integration/test_walking_skeleton_demo.py` | R-2: the docstring of `test_walking_skeleton_demo__budget__rerun_stays_within_90_requests` only. All 26 test functions and their names are identical; line offsets are unchanged up to the budget test and +2 from it onward (the docstring grew two lines); the assertion `second_count <= 90` and every other executable line are untouched; the suite still runs 136 passed | None — documentation only |
| `docs/demo/wire-walking-skeleton-demo.md` | R-1 PASS-name count 129 → 139 with re-measured output blocks; R-3 `--dry-run` outputs-file requirement (default `infra/cdk-outputs.dev.json` or `--outputs PATH`; missing/unreadable/URL-guard-refused → exit 2) | None — the dry-run statement matches the script (`main` loads outputs and runs `load_config` before the dry-run branch, `demo-walking-skeleton.py:4974-4981`); the hosted-notice/no-hosted-proof, `--allow-url`-narrowed, non-`VITE_` proxy-env and secret-name statements are unchanged; redacted scan finds no secret values, credential literals, ARNs or key ids |
| `docs/runbooks/walking-skeleton-demo.md` | R-1/R-3 dry-run outputs requirement and expected output blocks | None — same redacted checks clean; §4 operator IAM actions, callback-hmac describe-only, §8 hosted-Studio notice and §9 carry-forwards unchanged |
| `openspec/changes/wire-walking-skeleton-demo/factory/test-report.md` (not hashed) | stale digest line removed; R-1 count 139; R-6 conftest collection delta; R-8 warning note | None — redacted scan finds no secret value, sentinel, ARN or key id |

Independently re-verified: whole-tree collection with `tests/conftest.py` present is **1334 tests / 20 errors**, matching the R-6 record; `tests/conftest.py` itself is unchanged since round 1 (mtime 08:41:52Z) so the §7 assessment stands.

---

## 3. Checks run in this checkout (independent of the reports)

### Round 1 — run `11314cc7-…` (content PASS; record BLOCKED on the digest)

| # | Check / inspection | Result |
|---|---|---|
| 1 | `uv run pytest tests/security/test_walking_skeleton_demo.py -q` | **PASS** — 89 passed, 0 failed, 0 skipped |
| 2 | `uv run pytest tests/integration/test_walking_skeleton_demo.py tests/contract/test_walking_skeleton_demo.py tests/security/test_walking_skeleton_demo.py -q` | **PASS** — 136 passed (contract 14, integration 33, security 89); 19 expected Powertools idempotency UserWarnings, no errors |
| 3 | `npm --prefix apps/studio run test` | **PASS** — 20 files, 467 passed; the jsdom `HTMLCanvasElement.getContext` stderr line is the pre-existing axe color-contrast probe |
| 4 | `npm --prefix apps/studio run lint` | **PASS** — exit 0 |
| 5 | `npm --prefix apps/studio run typecheck` | **PASS** — exit 0 |
| 6 | `npx openspec validate wire-walking-skeleton-demo --strict` | **PASS** — valid |
| 7 | `uv run pytest tests/security/test_secret_scan_gate.py -q` (secret-scan gate tests) | **PASS** — 19 passed |
| 8 | `npm audit --omit=dev` (root workspace lockfile; `apps/studio` has no own lockfile — covered) | **PASS** — 0 vulnerabilities |
| 9 | `uv run --with pip-audit pip-audit` | **PASS** — no known vulnerabilities; 18 local `galaxy-*` workspace packages skipped as not-on-PyPI (expected) |
| 10 | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest wire-walking-skeleton-demo` before and after review | **MISMATCH to assigned** — both runs `6655f427…` vs. assigned `6e2dca75…`; fully explained in §2 (feature digest identical); status BLOCKED |
| 11 | Source scan of `apps/studio/src` (non-test) for `dangerouslySetInnerHTML`/`innerHTML` assignment, `localStorage`/`sessionStorage`, `console.` | **PASS** — no assignments; only prose comments; the sole `sessionStorage` use is the delivered pre-existing PKCE verifier/state in `lib/auth/cognito.ts` |
| 12 | Redacted `git grep -nE "(api[_-]?key|secret|password|token)\s*[:=]"` over the changed directories + deduped review (no values printed) | **PASS** — only identifiers, env lookups, function signatures and synthetic test doubles; no literal secret, bearer token or AWS key id |
| 13 | Redacted scan of `docs/demo/*`, `docs/runbooks/*` for `arn:aws`, `AKIA`/`ASIA`, 12-digit ids, key-like prefixes | **PASS** — none; only secret **names** (`galaxy/dev/…`) appear |
| 14 | `git status --porcelain -- infra contracts services packages docs/architecture docs/adr CHANGELOG.md` | **PASS** — empty (protected paths untouched; security test `protected_paths_have_no_change` also passes, incl. vs. `main` merge base) |
| 15 | Read `infra/lib/web-hosting-stack.ts` runtime config + CSP | **PASS** — no `VITE_EVENT_HUB_API_BASE_URL` in the hosted config; `connect-src 'self' <cognito>` at line 192 unchanged; hosted Studio resolves `eventHubApiBaseUrl` to `''` → notice, no request |
| 16 | Read the FIXME/manual paths: `vite.proxy.ts`, `vite.config.ts`, `DeadLetterScreen.tsx`, `deadLetterQueries.ts`, `deadLetterFormat.ts`, `clients.tsx`, `auth/config.ts`, `roles.ts`, `router.tsx`, `RootLayout.tsx`, `RoleGate.tsx`, `errors.ts` | **PASS** — matches the design section by section (see §4) |
| 17 | Read `scripts/demo-walking-skeleton.py` key paths (URL guard, link guard, `_safe_body`, AWS adapter, secret mirror/adopt, registry ensure/patch, CPQ template write/restore, seeded event, dead-letter leg, `restore_all`, `main`) | **PASS** — matches the design; remaining live paths are operator-gated (V-10) |
| 18 | Read `tests/conftest.py` | **PASS** — test-only, scope-limited, no failure masking (see §7) |
| 19 | Board: `board threads --open --to security-reviewer` (none), `board show m-5358` | **PASS** — m-5358 read; its claims (89 security tests, digest caveat, protected paths) re-verified above |
| 20 | Operator-gated live evidence (live demo run, local Studio walkthrough, leg 5 + perf, mocked e2e against a running Studio) | **SKIP** — operator gate at deploy; no hosted or live proof is claimed by the change |

No check FAILed. No secret value was printed; outputs above are redacted.

### Round 2 — run `54a50574-…` (this run; fresh receipt, recordable PASS)

| # | Check / inspection | Result |
|---|---|---|
| R2-1 | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest wire-walking-skeleton-demo` before review | **PASS** — `cb4b43e54ef294bf623e72967d85f6b9ed2dc2aab90f6d396372309ac8aa89e9` = assigned = latest PASS test receipt `76e2644e-…:1` |
| R2-2 | `uv run pytest tests/security/test_walking_skeleton_demo.py -q` | **PASS** — 89 passed, 0 failed, 0 skipped |
| R2-3 | `uv run pytest tests/integration/test_walking_skeleton_demo.py tests/contract/test_walking_skeleton_demo.py tests/security/test_walking_skeleton_demo.py -q` | **PASS** — 136 passed (contract 14, integration 33, security 89); 19 expected Powertools UserWarnings, no errors |
| R2-4 | `npm --prefix apps/studio run test` | **PASS** — 20 files, 467 passed |
| R2-5 | `npm --prefix apps/studio run lint` / `npm --prefix apps/studio run typecheck` | **PASS** — both exit 0 |
| R2-6 | `npx openspec validate wire-walking-skeleton-demo --strict` | **PASS** — valid |
| R2-7 | `uv run pytest tests/security/test_secret_scan_gate.py -q` | **PASS** — 19 passed |
| R2-8 | `npm audit --omit=dev` / `uv run --with pip-audit pip-audit` | **PASS** — 0 vulnerabilities; no known vulnerabilities (18 local workspace packages skipped, expected) |
| R2-9 | Delta since round 1: mtime sweep of hashed files + whole-tree collection `uv run pytest tests/ --collect-only -q -p no:cacheprovider` | **PASS** — only `tests/integration/test_walking_skeleton_demo.py` (docstring), `docs/demo/wire-walking-skeleton-demo.md`, `docs/runbooks/walking-skeleton-demo.md` changed among 2802 hashed files; collection 1334 tests / 20 pre-existing errors matches the R-6 record |
| R2-10 | Redacted secret scan of the changed docs and the test report (ARN/key-id/sentinel/secret-assignment patterns) | **PASS** — no hits; secret **names** only (`galaxy/dev/…`) |
| R2-11 | Integration test structure check: 26 `def test_` names and line offsets vs. round 1 | **PASS** — names identical; offsets +2 only from the budget test onward (docstring only); `second_count <= 90` unchanged |
| R2-12 | `git status --porcelain -- infra contracts services packages docs/architecture docs/adr CHANGELOG.md` | **PASS** — empty (protected paths untouched) |
| R2-13 | Feature digest recomputed against the test receipt | **PASS** — `d8f999673ab089714bedc316645ac40947dbc0a556217bbba2551080eea15b6e` = receipt `feature`; nothing outside row 9 Writes differs from the integration base |
| R2-14 | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest wire-walking-skeleton-demo` after review | **PASS** — `cb4b43e5…` (identical before and after) |
| R2-15 | Board: `board threads --open --to security-reviewer` (none), m-5358 shown, answered for this run; status posted | **PASS** — see §9 |
| R2-16 | Operator-gated live evidence (live demo, local Studio walkthrough, leg 5 + perf, mocked e2e) | **SKIP** — operator gate at deploy; no live or hosted proof claimed |

No check FAILed. No secret value was printed; outputs above are redacted.

---

## 4. Threat-model verification (STRIDE, Galaxy checks, V-1..V-10)

All rows of `factory/threat-model.md` §3 and §4 checked against shipped code and tests in round 1 and **re-confirmed in round 2 against the unchanged implementation** (only docs, a test docstring and the test report changed; §2.1). **Covered = yes** for every required mitigation; the two accepted residuals (I5, D2/D3) and E2 are the recorded accepted ones, unchanged.

### STRIDE

| # | Threat | Verified in the shipped change? | Evidence |
|---|---|---|---|
| S1 | Unauthenticated call to dead-letter reads/redrive or management writes | Yes | Every Studio request goes through `authFetch` with the in-memory Bearer token + `X-Correlation-Id` (`clients.tsx:100-122`); the script attaches a Cognito Bearer on every call (`_api_call` `818-845`, `_api_call_with_headers` `2541-2567`; hygiene test asserts the PM token only on project-management reads; `tests/integration/…:2168-2202`); no anonymous route or endpoint added; delivered `auth=config.auth_config()` on the hub handler (`dead_letters.py:424`) |
| S2 | Forged callback to `POST /callbacks/{systemId}` | Yes (delivered, unchanged; exercised) | No receiver change (`services/**` untouched); the retry leg re-points cosmos `callbackUrl` to `<hub>/callbacks/cosmos` (`demo-walking-skeleton.py:3216`) and `restore_all` re-sets both simulators (`4531-4568`); live HMAC verification is operator-gated (V-10) |
| S3 | Replayed/late callback resolves a wait twice | Yes (delivered, unchanged) | No wait/correlation change; the design's late-callback 200 no-op holds against the delivered receiver; script asserts the single fallout and completion outcomes (`act3_main_order`) |
| S4 | Devtools `cognito:groups` edit bypasses the Studio gate | Yes | `DeadLetterScreen` wraps content in `<RoleGate roles={EVENT_OPERATOR_ROLES}>` (`DeadLetterScreen.tsx:460-466`); `RoleGate` returns `AccessRefused` without mounting children (`RoleGate.tsx:22-34`); refusal tests assert `rendered.calls` length 0 (`deadLetterScreen.test.tsx:601-665`, `orderOperationsSecurity.test.tsx:709-738`); the API Cedar decision is the enforcement |
| S5 | Stale token claims after a group change | Yes | Server-side Cedar re-evaluates (`event-hub-stack.ts:181-185`); 403 renders `AccessRefused` with reason + correlation id and no data (S6 tests) |
| S6 | `orderOperations`/`customerProjectManager` calls the dead-letter API directly | Yes | Cedar operator statement grants the three actions only to `eventOperator` (`event-hub-stack.ts:102-112,181-185`); `admin` rides `adminFullAccess` (`identity-stack.ts:280`); `orderOperations` absent; component tests refuse `orderOperations`, legacy `order-operations`, `catalogManager`, `integrationEngineer` with zero reads |
| S7 | Tampered outputs file sends the admin token to an attacker host | Yes (ADV-1 fixed) | `_guarded_api_url` requires https, no userinfo, host = or ending in `.execute-api.us-east-2.amazonaws.com` (`522-555`); `load_config` guards all 11 API bases (`590-624`); `--allow-url` narrowed to loopback https without userinfo (`543-549`); security tests `allow_url_*` (15 refused cases incl. http/userinfo/execute-api/non-loopback, 7 loopback https accepted) |
| S8 | Dev proxy relayed to an arbitrary host | Yes | `resolveEventHubProxyTarget` (`vite.proxy.ts:30-54`) rejects non-https, userinfo, path/query/hash, non-execute-api/lookalike hosts and blanks→`null`; `vite.config.ts` binds `127.0.0.1:5174`, `strictPort`, `secure: true`, no `rewrite`/`configure`; `deadLetterProxy.test.ts` 13 tests; `GALAXY_EVENT_HUB_PROXY_TARGET` absent from `apps/studio/src` |
| T1 | Mass assignment via the registry PATCH | Yes | `_entry_drift` sends only drifted allow-listed fields (`demo-walking-skeleton.py:1157-1165,1289-1311`); the `IntegrationSystemPatch` allow-list and save-time validation are delivered (`registry.py` via the WSGI fake); contract test pins body shape |
| T2 | Template/expression injection in mappings | Yes | 12 fixed authored JSONata expressions sent as data (`_mapping_bodies`); no user-supplied expression; contract test compiles/validates them (`contract…__twelve_mappings…`) |
| T3 | Dead-letter body injects HTML/script | Yes | Body rendered from `deadLetterBodyText` as a text node in `<pre>` (`DeadLetterScreen.tsx:419-424`, `deadLetterFormat.ts:34-40`); event type from `body.detail.type` only, else `Unknown event type`; tests `studio__dead_letter_detail__body_as_text` (incl. markup-as-text case, line 276) and `orderOperationsSecurity.test.tsx:597-616`; source guard planted-sample tested |
| T4 | Hostile `?messageId=` | Yes (ADV-2 fixed) | `messageId` trimmed twice and passed only as `params.path.id` (`deadLetterQueries.ts:140,181`, `DeadLetterScreen.tsx:210`, `router.tsx:59-62`); openapi-fetch encodes path params (`openapi-fetch/dist/index.mjs:458`); tests at hook (`deadLetterQueries.test.tsx:510-524`) and screen (`deadLetterScreen.test.tsx:1041-1090`) assert only `/deadLetter` and `/deadLetter/{id}` are called |
| T5 | Duplicate/replayed redrive | Yes | One key per dialog instance, reused on resubmission, rotated after success (`DeadLetterScreen.tsx:122-132`); POST with `Idempotency-Key` and no body (`deadLetterQueries.ts:179-184`, `tests/security/…:861-863`); server requires the header (`dead_letters.py:413`) and is idempotent (`422-424`); S10/S14 + WSGI harness tests pass |
| T6 | Two operators redrive concurrently | Yes | No optimistic row removal (`DeadLetterScreen.tsx` re-reads via `onSettled` invalidation); 404 renders the refusal banner + refresh (S12); delivered 30 s visibility window unchanged |
| T7 | CPQ template row overwritten or left stale | Yes | `CPQ_TEMPLATE_UPDATE_EXPRESSION` sets exactly two paths (`129-132`) on key `{pk: TEMPLATE#tpl-ott-dia-3site, sk: TEMPLATE}` (`1677-1689`); origin read via the read-only control API (`1692-1717`); restored after the refusal leg and in `finally` (`restore_all` `4570-4597`); restore failure → `RESTORE FAILED`, exit 1 (`main` `4996-5013`; integration test `…__restore_failure__exits_1_with_RESTORE_FAILED_and_runbook`) |
| R1 | Operator denies redrive | Yes | Delivered handler writes `event_redrive_audit` with the token subject (`dead_letters.py:97`, `301-318,377-393`); the UI writes no audit |
| R2 | Same key leaves two audit rows/redrives | Yes | Delivered idempotency gateway (`dead_letters.py:422-424`); WSGI harness test asserts replay returns the original 200 and redrives once (`integration…__wsgi_harness__redrive_same_key_replays_and_different_key_404`) |
| R3 | Demo leaves environment altered with no record | Yes | `restore_all` resets cpq/cosmos/oso, re-sets `callbackUrl`, restores the template, prints left-open status; failures exit 1 with the runbook name (`4480-4599`, `4996-5013`); runbook §5/§6 lists cleanup |
| I1 | Dead-letter data reaches an unauthorized caller | Yes | Gate miss → zero reads; 403 → `AccessRefused` reason + correlation id, no data; 404 detail → no body (S6/S7/S8/S9/S16 tests) |
| I2 | Secret in output, message or header dump | Yes | `_safe_body` returns only TMF fields or sorted key names (`689-718`); no header logging (`_api_call` docstring, `http_request` `271-289`); sentinel redaction tests over stdout/stderr and raised messages (`security…:521-546`, `integration…:3321-3372,3402`); api-key mirror prints names only (`security…:584-605`) |
| I3 | Secret in the Studio bundle/source | Yes | Only `VITE_EVENT_HUB_API_BASE_URL` (a URL); no `VITE_*KEY*` in non-test source; proxy env absent from `apps/studio/src` (`security…:898-922`, `orderOperationsSecurity.test.tsx:663-678`) |
| I4 | Token stored or logged | Yes | New modules use no `localStorage`/`sessionStorage`/cookie and no `console` (`security…:810-895`, `orderOperationsSecurity.test.tsx:617-662`); tokens remain in memory (delivered `AuthProvider`/`cognito.ts`, PKCE verifier only) |
| I5 | `eventOperator` sees every consumer's DLQ body | Accepted residual | Unchanged from the threat model; the role is the boundary; no customer-scoped IDOR applies to operator tooling |
| I6 | IDOR — PM reads another customer's project | Yes | Act 4 uses the `galaxy-pm` token; the request-hygiene test asserts every project-management request carries the PM token and every other request the admin token (`integration…:2185-2202`); delivered row-scoped read and 403 on unassigned filters unchanged |
| I7 | Secret in durable step results, events, persisted rows | Yes | No durable step added; seeded DLQ body ids/states only, secret-shaped walk clean and `assert_no_secrets` passes (with planted-secret mutation) (`security…:710-737`, `contract…__seeded_event_matches_asyncapi_envelope_and_carries_no_secret`); registry holds ARNs only |
| I8 | Token exfiltrated to a wrong host | Yes | Trusted build/runtime bases; hosted CSP `connect-src 'self' <cognito>` unchanged (`web-hosting-stack.ts:192`); dev proxy target guarded; script URL guard; no URL built from bodies/projections |
| I9 | Seeded message persists beyond the run | Accepted residual | Documented: 14-day DLQ / 4-day source-queue retention, listener unregister command in the runbook |
| I10 | Banners disclose data | Yes | Banners render the server TMF `Error` fields only; network errors show `Could not reach the API.` with no correlation id (S6/S12/S15 tests) |
| D1 | Poll/refresh storm | Yes | `FALLBACK_POLL_MS` = 30 000 asserted (`security…:925-949`); one list request per load/retry; zero requests when unconfigured or refused; no live subscription |
| D2 | Delivered live-receive cost of the list endpoint | Accepted residual | Unchanged delivered behaviour; bounded by 30 s floor and one in-flight query |
| D3 | Demo listener queue accumulation | Accepted residual | Consumer-less by design; 4-day retention; runbook unregister; documented constraint |
| E1 | Client-side role manipulation elevates access | Yes | Same as S4: UI gate convenience only; API Cedar 403; zero reads on a miss |
| E2 | `galaxy-admin` performs unenumerated/unrecoverable mutation | Accepted residual | Enumerated stage call set; request budgets asserted (re-run 87 ≤ 90, first run 105 ≤ 160, registration 30 ≤ 30); no direct DSQL write; every mutation idempotent or restorable; only the CPQ template row is written via DynamoDB and it is restored |
| E3 | Operator IAM over-granted | Yes (ADV-3 fixed) | No IAM created; runbook §4 lists the minimal actions; `get_secret_value` never called for callback-hmac (AST test) and `create_secret` only for the registry api-key (`security…:623-677`) |
| E4 | Mirrored api-key widens the hub's `GetSecretValue` | Yes | Mirror writes the existing value only at `galaxy/dev/integration-hub/registry/<sys>/api-key` (`1181-1209`); the hub grant stays prefix-scoped (`integration-hub-stack.ts` untouched); callback-hmac adopted, not duplicated |

### Galaxy-specific and common checks

| Check | Result |
|---|---|
| SSRF on user-influenced URLs | Covered — script URL/link guards; proxy target guard; hub SSRF guard and simulator `callbackUrl` guard are delivered and unchanged; no URL derived from response bodies/projections |
| Callback spoofing/replay | Covered — delivered HMAC receiver unchanged; retry leg re-points to the hub receiver; late-callback duplicate no-op by design; live verification operator-gated |
| IDOR/tenant isolation | Covered — dead-letter is role-gated operator tooling (Cedar `eventOperator`/`admin`), not customer-scoped; PM Act 4 read uses the scoped token and the delivered row filter |
| Prompt injection / agent tool overreach | N/A — no agent, MCP tool, Gateway route, model profile, prompt, guardrail or eval in this change |
| Secrets in durable step results/logs/events/persisted state | Covered — no durable step changed; seeded body clean; `_safe_body`/redaction tests; no secret in bundle, docs, tests or printed output |
| Mass assignment in TMF PATCH | Covered — `IntegrationSystemPatch` closed allow-list; registry PATCH sends only drifted fields; lifecycle PATCHes send one `lifecycleStatus` field; redrive has no body |
| Unsafe deserialization / dynamic evaluation | Covered — `json`/`JSON.parse` in `try/except`, no `eval`/`exec` in the script or Studio; JSONata expressions are fixed authored mappings |
| Frontend token handling / XSS / CSP | Covered — in-memory JWT, no storage in the new view, text-node rendering, generated client only, CSP unchanged and compatible with same-origin `'/'` (row 33) |
| cdk-nag / IAM least privilege | N/A for this change — `infra/**` untouched; the only IAM exercised is the existing operator profile and delivered roles |
| DLQ replay safety | Covered — redrive idempotent via gateway, one key per confirmation, no body, replay returns the original 200, second key after success → 404 (WSGI harness); redriven copy lands in the consumer-less queue; delivered consumers dedupe on event id |

### Verification items V-1..V-10

| Item | Status | Evidence |
|---|---|---|
| V-1 URL guard | **Verified** | `tests/security/…` URL guard (28 refused inputs incl. `http`, other Regions, lookalikes, loopback/private/metadata, userinfo, empty/non-string; 5 guarded bases accepted), detector-not-vacuous, `--allow-url` narrowed (ADV-1: 7 loopback https cases accepted, 15 refused incl. http/userinfo/execute-api/non-loopback), link-URL guard (8 refused, 4 accepted), every config base guarded at load, `--dry-run` zero network |
| V-2 Request hygiene | **Verified** | `integration…__request_hygiene__correlation_and_idempotency`: fresh `X-Correlation-Id` on every request; idempotency keys on hub POST, probe order, fallout actions, redrive; redrive `data == b""`, no `Content-Type`; budgets: registration 30 ≤ 30, first run 105 ≤ 160, re-run 87 ≤ 90 (`integration…__budget__rerun_stays_within_90_requests`) |
| V-3 Redrive idempotency | **Verified** | Studio S14 + WSGI harness: same key returns the original 200 and redrives once; message leaves the list; different key after success → 404 `NotFound` |
| V-4 CPQ template write/restore | **Verified** | Constant two-path `UpdateExpression`; origin read via the read-only control API; restore after the refusal leg and in `finally`; restore failure → `RESTORE FAILED` and exit 1; draft reference refused `400 InvalidInput` (integration tests) |
| V-5 Secret redaction | **Verified** | Sentinel secrets absent from stdout/stderr and raised messages; `_safe_body` TMF fields or key names; mirror prints names only; callback-hmac `describe_secret`-only (fake + AST); `get_secret_value` never called for callback-hmac; `create_secret` only for registry api-key |
| V-6 Seeded DLQ body | **Verified** | Secret-shaped walk clean; no `AKIA`, sentinel, `arn:aws` or token-shape run; `assert_no_secrets` passes and rejects planted secrets; matches the AsyncAPI envelope (contract test) |
| V-7 Role gate, zero reads, safe rendering | **Verified** | S1–S17 component tests (46 in `deadLetterScreen.test.tsx`, 36 in `deadLetterQueries.test.tsx`, 13 in `deadLetterProxy.test.ts`, 12 in `runtimeConfig.test.ts`; 107 focused suites passed), role-gate zero-read cases, `orderOperationsSecurity.test.tsx` source assertions and route-level refusal cases, axe WCAG 2.2 AA clean on list/detail/refusal/error/notice/dialog |
| V-8 Hosted notice | **Verified statically** | Hosted runtime config carries no event-hub address (`web-hosting-stack.ts:67-77`); Studio resolves `''` → `eventHub: null` → notice, zero requests (`runtimeConfig.test.ts`, S16 tests, e2e gated spec skipped without env); no hosted proof is claimed |
| V-9 Code-review checks | **Verified** | `params.path.id` only + openapi-fetch encodeURIComponent; hostile-param tests; Vite config no `configure`/rewrite/header log, `host: '127.0.0.1'`, `strictPort`, `secure: true`; proxy forwards headers unchanged and adds none; no `console` in the new modules; generated `createEventHubClient` with no redrive body (`requestsBody?: never`); no secret value in docs/tests |
| V-10 Operator-gated evidence | **Pending (SKIP)** | Live demo run, local Studio walkthrough, leg 5 + `perf`, mocked e2e against a running Studio are operator-gated at deploy; runbook §10 marks them pending; the change claims no live or hosted proof |

---

## 5. Findings

### Blocker / major

None.

### Minor advisories (non-actionable, advisory disposition — do not block PASS)

| ID | Severity | Owner | File:line | Explanation | Fix guidance |
|---|---|---|---|---|---|
| A-1 | minor (advisory) | product-analyst (roadmap doc owner; coordinator may apply) | `docs/roadmap/consolidate-requirements-and-close-stakeholder-gaps.md:23` (row 33) | Carry-forward record incomplete: the threat model §6 and design (`design.md:1052`) carry the read-only `orderId` filter on `listMilestone` to row 33 `assign-projects-through-user-groups`, and the runbook §9 records it there, but the roadmap row 33 description does not name it. Row 33's Writes already include `services/project-management` and its contract, so the future change can implement it; only the description is silent. No security impact in this change (the filter does not exist in the contract and is not implemented). | Add "and the read-only `orderId` filter on `listMilestone`" to the row 33 description (or the capability notes), matching threat-model §6 / runbook §9. |
| A-2 | minor (advisory) | frontend-developer | `apps/studio/src/lib/auth/config.ts:57`, `apps/studio/src/lib/api/clients.tsx:52` | `StudioEnv.eventHubApiBaseUrl` and `GalaxyStudioClients.eventHub` are typed optional on the input interfaces (for pre-existing unassigned test literals). A future hand-built env/clients object could omit them; the behavior fails safe (`eventHub: null` → notice, zero reads; `ClientsProvider` resolves `?? null`; `useApi()` returns the resolved non-optional shape) so there is no security or behavior gap today, but the type no longer forces the field to be supplied. | Make both fields required on the input types (or on `ClientFactoryOptions` only, which is already optional by design) once the unassigned test literals that omit them are next edited. |

No advisories require action for this gate; both are recorded for their owners and posted on the board as non-actionable messages.

---

## 6. Residual risks and carry-forwards (confined?)

- **Accepted residual risks (unchanged from the threat model):** cross-consumer dead-letter visibility for the `eventOperator` role (I5); the delivered live-receive cost/latency of the dead-letter list (D2); the consumer-less demo listener queue and the 4-day redriven copy (D3, I9); the `galaxy-admin` token used by the operator-run harness with an enumerated, request-budgeted, restorable call set (E2). All documented; none introduced by shipped code beyond what the threat model accepted.
- **Carry-forwards confined — confirmed:**
  - Hosted Studio `/tmf-api/event/*` forwarding + hosted event-hub address (`'/'`, same-origin, CSP-compatible) → `assign-projects-through-user-groups` (row 33, roadmap line 23 includes the forwarding clause); Portal live → row 33. **Not implemented here** (`infra/**` untouched; hosted config has no address).
  - Studio live channels `/orders/{orderId}`, `/ops/fallout`, bridge, authorizer extension, CSP `connect-src` for `wss://`, bridge channel validation and authorizer role mapping → full-platform row 19 `add-studio-ops-cockpit` (roadmap `full-platform.md:40`); runbook §9 lists them. **Not present here** (no live subscription in the dead-letter modules; `apps/studio` adds only the dead-letter route).
  - ADV-2 `listMilestone` `orderId` filter → row 33 (see A-1 for the roadmap description wording gap). **Not implemented here** (no project-management/contract change).
  - Architecture brief → row 24 `refresh-architecture-brief` (`full-platform.md:45`); `docs/architecture/**`, `docs/adr/**`, `CHANGELOG.md` untouched (protected-paths check empty; security test asserts it including vs. `main`).
  - SEC-1/SEC-2 pre-existing Studio advisories → unchanged, recorded in `proposal.md:198-199` and threat-model §6, not touched by this change.
- **Hosted proof / no-live claim:** both docs state the hosted Studio shows the not-configured notice with no list, no redrive and no request until row 33 merges, and that no hosted proof is claimed (`docs/demo/…:32-36,168-172,607-642`; `docs/runbooks/…:290-305`). Consistent with the code and config.
- **Demo listener hygiene:** `sqs:walking-skeleton-demo` remains consumer-less; the seeded event is a synthetic `PlanItemFalloutEvent`; runbook §5/§6 gives the unregister/cleanup commands. Recorded as an operational constraint.

---

## 7. `tests/conftest.py` assessment

Read in full (`tests/conftest.py`, 40 lines, untracked new file reserved in row 9 Writes by the coordinator's `ac0f258c`).

- **Test-only:** it contains only pytest hooks (`pytest_collectstart`, `pytest_pycollect_makemodule`, `pytest_collect_file`) and one private helper; it imports `sys`, `pathlib.Path` and `pytest`; it defines no fixtures that alter application behavior and touches no production module.
- **Scope-limited:** `_purge_stale_module` returns immediately unless the collected path is a `*.py` file whose name starts with `test_`; it only removes a module from `sys.modules` when an existing entry's `__file__` resolves to a *different* path — i.e. exactly the same-basename collision between `tests/{contract,integration,security}/test_walking_skeleton_demo.py` (and the existing `test_user_groups.py` trio) under pytest's default `prepend` import mode. Helper modules (`conftest`, `fakedb`, `principals`, …) are never touched.
- **No security impact:** it is not imported by any runtime or deployable code, is not referenced by `pyproject.toml` packaging, and cannot affect the demo script (which loads the script file and `tests/integration/cognito_auth.py` directly by path).
- **Does not mask failures:** it never skips, xfails, marks, monkeypatches or swallows exceptions; every test still runs and reports. It only prevents an import-time `ImportMismatchError` that would otherwise stop collection of the three same-basename modules in one process. The test-report correctly notes that the repo-wide `uv run pytest tests` still hits pre-existing unrelated collection errors that this hook does not fix.
- **R-6 delta re-measured (round 2, independent):** `uv run pytest tests/ --collect-only -q -p no:cacheprovider` reports **1334 tests collected, 20 collection errors** with the conftest present — identical to the test-report's R-6 record; the 20 errors are the documented pre-existing optional-dependency (`fpdf`, `jsonata`, `aws_durable_execution_sdk_python_testing`, `inventory_sync`) import failures outside this change. The conftest file itself is unchanged since round 1.

Conclusion: acceptable, no security finding.

---

## 8. Dependency audits, secret scan and source guards

Re-run in round 2 with the same results (no dependency or source change since round 1).

- `npm audit --omit=dev`: **0 vulnerabilities** (root workspace; `apps/studio` has no separate lockfile).
- `uv run --with pip-audit pip-audit`: **no known vulnerabilities**; 18 `galaxy-*` local workspace packages skipped as not on PyPI (expected).
- Secret-scan gate tests (`tests/security/test_secret_scan_gate.py`): **19 passed**.
- Redacted secret-literal scan over the changed trees + docs: only identifiers, env lookups and synthetic test doubles; no real secret, bearer token or AWS key id; docs carry secret **names** only (`galaxy/dev/…`).
- Studio source guards (unit + security suites): no `dangerouslySetInnerHTML`/`innerHTML`, no browser storage in the new modules (the only `sessionStorage` is the delivered PKCE verifier/state), no `console`, no hand-written `fetch`, no `VITE_*KEY*`, no `GALAXY_EVENT_HUB_PROXY_TARGET` under `apps/studio/src`, `FALLBACK_POLL_MS` = 30 000, `EVENT_OPERATOR_ROLES = [eventOperator, admin]`, role gate and zero-read tests.
- No new npm or Python dependency was added (`package.json`/`package-lock.json`/`pyproject.toml`/`uv.lock` unchanged).

---

## 9. Board

- Round 1 (`11314cc7-…`): `board threads --open --to security-reviewer` none; m-5358 read; answered m-5368; status m-5371; advisories m-5370 (A-1) and m-5369 (A-2). All prior advisories m-5307..m-5309 verified fixed in the shipped code and tests.
- Round 2 (`54a50574-…`, this run): `board threads --open --to security-reviewer --change wire-walking-skeleton-demo --run 54a50574-…` none; m-5358 re-read and answered for this run; status posted for the re-review result (fresh receipt, digest `cb4b43e5…`, testRun `76e2644e-…:1`, PASS). A-1 and A-2 remain recorded (advisory); no new advisory or finding was added in round 2.
- Ownership note: the handoff lists A-1's owner as `product-analyst` (the role whose roster scope is `docs/roadmap/*`; the board message names the coordinator, who maintains roadmaps in practice) and A-2's owner as `frontend-developer`.

---

## 10. Verdict

**PASS** — every required STRIDE and Galaxy-check mitigation is present in the shipped code and pinned by passing tests; V-1..V-9 are verified against the unchanged implementation, V-10 is the operator-gated deploy evidence (SKIP, nothing claimed). No blocker, no major; two minor advisories (A-1, A-2) with advisory disposition, unchanged from round 1.

**Recordable as PASS** — the checkout snapshot digest equals the assigned digest and the latest PASS test receipt's digest before and after this review: **digest `cb4b43e54ef294bf623e72967d85f6b9ed2dc2aab90f6d396372309ac8aa89e9`**, **testRun `76e2644e-b374-456b-9258-6779c76c1c71:1`**, validationRun `189c06b8-4668-460f-8fb1-4f6fec870c32:1`, feature digest `d8f999673ab089714bedc316645ac40947dbc0a556217bbba2551080eea15b6e` equal to the receipt's `feature` value. Round 1's digest mismatch is resolved; the delta since round 1 is documentation, one test docstring and the test-report only (§2.1), with no security regression.
