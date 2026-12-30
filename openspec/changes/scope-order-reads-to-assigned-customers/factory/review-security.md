# Security review: scope-order-reads-to-assigned-customers (code, cycle 3)

Mode: `code` (after tests pass) — **cycle 3**, re-verifying the whole change at
implementation digest `2f8e25fc` after the CR-6/CR-10 smoke-script fix (commit
`e7c0b220`) and test-report refresh (HEAD `919672b1`). Cycle 2 (PASS at digest
`e0bb5199`, advisories SV-1/SV-2) is superseded by this report. **No production
service, package, infra, contract or UI file changed since cycle 2**; the only
production-facing file touched in this delta is the test tool
`scripts/smoke_scope_order_reads.py`.

Inputs reviewed this cycle: `factory/threat-model.md` (all STRIDE rows, Galaxy
checks, build-verification points §8), cycle-2 `factory/review-code.md` (CR-6
major, CR-10 nit, carried advisories), final `factory/test-report.md` at
`2f8e25fc`, `factory/deploy-report.md`, `factory/log.md` (entries 54–57),
tasks.md, specs/**, `design.md` (CR-10/CR-6 wording), contracts 1.5.0 / 1.1.0,
`scripts/smoke_scope_order_reads.py` (CR-6/CR-10 fix in `e7c0b220`),
`tests/integration/*.py`, `docs/runbooks/scope-order-reads-to-assigned-customers.md`,
`docs/demo/scope-order-reads-to-assigned-customers.md`, and the deltas
`cbe3cf81..HEAD` (CR-6/CR-10 fix + report refresh) and `0c3e6ab9..HEAD` (whole
change since cycle 2).

## Verdict

**PASS.** No blocker or major security defect. Both cycle-2 advisories (SV-1,
SV-2) are **verified fixed** in code, self-check and report. One new minor
advisory (SV-3 — operator-doc self-check line count, wording only, no security
impact) is recorded and posted as a non-actionable board message; it does not
change the verdict.

- Implementation digest (verified before and after review):
  `2f8e25fc66ebc1a9bad11aef12cd400b55825bfdd7363a4669a334f2e8123fb6`
- Test run echoed from the assignment: `9cdd93f1-c092-4954-acdd-04a64379f73c:1`
- Validation: `npx openspec validate scope-order-reads-to-assigned-customers --strict` → PASS.
  `software-factory validation check` is denied to agent sessions (`permission.rejected`) →
  **SKIP** via CLI; receipt `46aad894-4cc6-4f60-85cb-3b67d33dc238:1` confirmed from
  `factory/test-report.md` and `factory/log.md`.
- Board: no open threads addressed to `security-reviewer` for this run. m-4902
  (SV-1) and m-4901 (SV-2) answered in-thread verifying the fixes (replies
  m-4923 / m-4924); `board verify`/`close` is refused for `message`-kind threads
  (`message is not an actionable kind`), so the answer reply records the
  raiser's verification. New advisory message: m-4925 (SV-3 → tech-writer).

## Findings

| Id | Severity | Disposition | Owner | File:line | Finding |
|---|---|---|---|---|---|
| SV-1 | minor | **resolved / verified fixed** | devops-engineer | `scripts/smoke_scope_order_reads.py:2284` (`_portal_linked_order_check`), `:1170-1193` (`unknown_linked_order_problems`), `:1233-1265` (`scoped_state_problems`), `:1120` (`portal_check_verdict`) | **Cycle-2 advisory (smoke Portal unknown-linked-id classification) is fixed.** Now verified in code and self-check (details below). Same defect was the code-reviewer's CR-6 major; the fix restores the documented spec-correct 404 assertion without weakening scope checks. No security impact in the product (unchanged); the test tool now enforces the spec's 404 for unknown ids as well. |
| SV-2 | minor | **resolved / verified fixed** | test-engineer | `openspec/changes/scope-order-reads-to-assigned-customers/factory/test-report.md:6,114,194,204,208` | **Cycle-2 advisory (stale `containsAny`/live-smoke wording) is fixed.** The refreshed report now states real-Verified-Permissions `containsAny` passed **5/5 live on 2026-12-30** in the deploy-stage smoke with the fallback not invoked, and lists only the post-CR-6 live smoke re-run and baseline-adjusted live p50/p95 as pending (Stage 11); warnings note added (`CR-3`) and open advisories (`CR-7`, `CR-8`) recorded honestly. No secrets or real customer data (grep clean). |
| SV-3 | minor | advisory | tech-writer | `docs/runbooks/scope-order-reads-to-assigned-customers.md:551-553` | **Operator runbook self-check count is stale (wording only, no security impact).** The runbook says `--self-check` prints **51 `PASS` lines** and lists only D1–D4 controls; after the CR-6/CR-10 fix the script prints **56 `PASS` lines** (37 legs + 19 controls, exit 0), including the CR-6 unknown-404 and CR-10 scoped-state controls. Runbook section 10 and item 10 Portal statements already match the fixed script (admin-classified per-order 200/403/404, unknown via admin GET 404). **Fix guidance:** update the expected count to 56 and add CR-6/CR-10 to the control list at the next docs refresh. Posted as non-actionable message m-4925. |

Carried code-review advisories from cycle 2 (CR-1, CR-2, CR-7, CR-8; CR-3,
CR-4) remain open non-security follow-ups (dead helper, duplicated constants,
test cleanup orphan rows, recursive inherited-key test derivation, warnings
note now done, log narrative count) and are recorded in `factory/review-code.md`;
none is a security defect. SV-1/SV-2 are closed by this cycle. No new security
finding beyond SV-3.

## Delta security assessment (`cbe3cf81..HEAD`, CR-6/CR-10 fix)

`git diff --name-only 0c3e6ab9..HEAD -- services packages contracts infra apps agents`
is **empty** — no production service, package, infra, contract, spec or UI file
changed since cycle 2. `git diff --name-only cbe3cf81..HEAD -- scripts tests docs design.md contracts services apps agents packages`
lists only `scripts/smoke_scope_order_reads.py`; the rest of the delta is
`factory/*.md`, `.opencode/board/messages/**` and `design.md` unchanged in this
step. Lockfiles (`uv.lock`, `package.json`, `package-lock.json`, `pyproject.toml`,
per-package manifests) are unchanged. The cycle-1/2 product security verification
therefore continues to apply; the test-tool delta was reviewed for new security
risk:

- **CR-6 Portal classification (`scripts/smoke_scope_order_reads.py:2284-2435`,
  `:1170-1193`, `:1120-1167`):**
  - *Unknown classification:* a milestone-linked order id absent from
    admin-derived `effective_keys` is probed with `GET /productOrder/{id}`
    using the existing **admin token** (same `api.request` client, validated
    base URL; read-only GET, no new AWS call, no write). `admin 404` → counted
    `unknown` and `galaxy-pm` GET `/productOrder/{id}` is asserted by
    `unknown_linked_order_problems` via `refusal_problems(pm_response, 404,
    forbidden_substrings=(order_id,), expected_reason="NotFound")`
    (`:1187`): status 404, body is a TMF `Error` object with keys ⊆ TMF Error
    keys, `code` 404, `reason` `NotFound`, **no `X-Total-Count`/`X-Result-Count`
    headers**, and the body must not contain the order id. `admin 200` is
    classified from the order body's own refs or the supplemented parent's
    effective refs (`_effective_keys_from_admin_body`, `:1195`); any other
    admin status (403/5xx/timeout) remains `unclassified`, which fails the leg.
  - *No weakening of scope/hiding assertions:* in-scope linked orders still
    require PM `200`; out-of-scope/no-customer linked orders still require PM
    `403` TMF `Error` via `refusal_problems(... forbidden_substrings=(order_id,))`
    (`:2409`) and a `200` leak fails on status; `portal_check_verdict` (`:1120`)
    fails on any `in_scope_failures`, `out_scope_failures`, `unknown_failures`
    or `unclassified`. An unknown id never passes on PM `200` or `403`: the
    self-check `_Non404UnknownPortalApi` control proves a PM `200` on an
    unknown id yields `unknown_404=0 unknown_bad=1` and `ok=False`; a 403 for a
    known unknown is rejected by `refusal_problems` status check. The
    spec-mandated 403-vs-404 existence distinction is preserved (403 for
    existing out-of-scope, 404 for unknown), matching design.md:918/938 and the
    cloud suite.
  - *New self-check controls (3):* unknown linked id passes
    (`unknown=1 unknown_404=1 in_scope_200=2 out_scope_403_ok=2`); clean-404
    refusal integrity rejects a count-header 404 and a 403; unknown with
    non-404 PM fails the leg. All pass in fresh `--self-check` (`:3469-3566`).
  - *No secrets/logging change:* the added paths reuse `LiveSmokeApi.request`
    (`:1814`) which sends the bearer token only in the request header and
    returns status/body/headers; failure detail lines include only status,
    reason and dev order ids (`unknown_failures` entries), never tokens,
    passwords or customer payloads. No `print` of token/secret added. URL guard
    `validate_api_url` (`:562`, https + `*.execute-api.us-east-2.amazonaws.com`
    unless `--allow-url`) and the AST command guard (`subprocess`/`pty`/`shlex`/
    `os.system`/deploy/destroy rejected) are unchanged and still pass self-check.
  - *Read-only:* only `GET` calls added (`admin GET /productOrder/{id}` and the
    scoped `GET /productOrder?state=inProgress`); no POST/PATCH/DELETE, no
    infrastructure or database writes.
- **CR-10 scoped `state=inProgress` leg (`:2611-2643`, helpers `:1211-1265`):**
  `derive_scoped_state_count` derives the expected `customer-a` `inProgress`
  count from the admin product paging and effective keys; `scoped_state_problems`
  asserts status 200, `X-Total-Count == expected_total`,
  `X-Result-Count == min(limit, expected_total)`, item count equals the result
  count, and every item is `state == "inProgress"` with `customer-a` in its
  customer references. An unscoped or larger total fails (self-check control
  proves `bad_total=3` vs derived 2 fails). Self-check control (`:3568`) passes.
  Design.md:1158 (`state` totals scoped to the same predicate) now matches the
  delivered script (design/implementation drift closed).
- **Test-report refresh (`factory/test-report.md`):** aligned at digest
  `2f8e25fc`/commit `e7c0b220`; states `containsAny` 5/5 live, fallback not
  invoked, only post-CR-6 live smoke re-run and baseline-adjusted live
  p50/p95 pending (Stage 11); 56 PASS self-check lines; warnings note; open
  advisories CR-7/CR-8. No secrets/tokens/real customer data; no overstated
  claim (live re-run explicitly pending). Honest.
- **Docs/design (`docs/runbooks/...`, `docs/demo/...`, `design.md`):** unchanged
  in this delta except prior cycle alignment; runbook section 10/item 10 Portal
  statement (admin-classified per-order 200/403/404, unknown via admin GET 404)
  now matches the fixed smoke; design line 1158 matches CR-10; no secrets and
  only demo customer keys. Stale self-check count 51 → SV-3 advisory above.
  No misleading security claim found.

## Threat-model build-verification points (§8) — cycle-3 status

Product code, infra, contracts, Cedar permits and migrations are unchanged
since cycle 2; points re-confirmed fresh at this digest:

| # | Point | Result | Evidence |
|---|---|---|---|
| 1 | Cedar text and schema | **Verified (unchanged)** | No production file changed since cycle 2 (`git diff 0c3e6ab9..HEAD -- services packages contracts infra apps agents` empty); cycle-1/2 verification stands (five additive permits, two schema actions, three entity types in `infra/lib/identity-stack.ts`; `validationSettings.mode: OFF`; four unrestricted-role negations; `containsAny(context.targetCustomers)`; `principal is User`/`Client` guards). Infra jest re-run: 4 suites / 151 tests pass. |
| 2 | Real-Verified-Permissions smoke | **Verified live (5/5); post-CR-6 smoke re-run pending Stage 11** | Deploy report and runbook §9/design.md:1192 record the 2026-12-30 live smoke TM-04 real-VP `containsAny` 5/5 PASS with `_CONTAINS_ANY = False` fallback not invoked. The post-CR-6 live smoke re-run remains the Stage 11 operator gate (not run by this review). |
| 3 | Handler order and counts | **Verified (unchanged)** | Production handlers untouched since cycle 1/2; fresh security suite 244 pass and contract scope suite 45 pass reconfirm parse/validate (0 VP calls) → collection gate → load + effective keys in one transaction → record decision with `targetCustomers`; refusal/count assertions intact. |
| 4 | Refusal integrity | **Verified (unchanged + smoke tool)** | Fresh security 244 pass (TMF-error-only refusal bodies, no order data/counts, correlation echo, audit rows, success reads write none). Smoke self-check `refusal_problems` control passes and the new unknown-404 path asserts clean 404 TMF Error with no data/count headers; out-of-scope 200 leak still fails. |
| 5 | SQL and projection | **Verified (unchanged + live recorded)** | Production SQL unchanged since cycle 1 (parameterized, fixed literals, `ANY(%s)` scope predicate; service-ordering read-only projection). Test-report records live dev projection 132 own / 0 inherited / 132 total matching admin-derived customer-bearing orders; backfill read-only re-run would insert 0 rows (idempotent). |
| 6 | Migrations | **Verified (unchanged + live recorded)** | Migrations 0037–0040 byte-identical (unchanged); test-report records all four applied once; backfill idempotent; bundle tests 13/11 unchanged. |
| 7 | Logs and secrets | **Verified** | No new secret/env/IAM/KMS; lockfiles unchanged; secret grep on smoke script, scope tests, runbook, demo and design clean (only parameter names and secret *names*/env lookups); smoke output/error text carries statuses, dev ids and counts only; test-report grep for tokens/ARNs/passwords/account ids clean. No customer payload/keys logged. |
| 8 | Dependencies | **Verified (unchanged)** | `npm audit --omit=dev` 0 vulnerabilities. `uv export --frozen --no-hashes --all-packages` + `pip-audit --requirement … --no-deps` reports exactly one pre-existing advisory: `pillow 13.0.0` CVE-2026-137940 (agent/ADK transitive dependency; lockfiles untouched by the change). Internal `galaxy-*` workspace packages are skipped by pip-audit (not on PyPI, expected). No change-introduced finding. |
| 9 | Infra | **Verified (unchanged)** | `npm run synth --workspace @galaxy/infra` exit 0, cdk-nag clean (no findings; only the pre-existing unrelated Orchestration `DurableConfig` INFO annotation); no new resources/acknowledgments; infra jest 151 pass. |
| 10 | Frontend | **N/A / Verified** | No UI file changed in the change or fix round; no token storage or unsafe HTML change. |
| 11 | Tests and traceability | **Verified (fresh + recorded live)** | Fresh local: security suites 244 passed (73 warnings, matching report), contract scope suite 45 passed, infra 151 passed, ruff check/format clean, openspec strict valid, smoke `--self-check` exit 0 (56 PASS / 0 FAIL). Test report maps every scenario (0 unmapped / 0 failing); cloud-gated dev suite final run 12/12 on dev at this digest (test-engineer receipt; transient throttling re-run recorded honestly). |
| 12 | DSQL snapshot consistency | **Verified, wording bounded** | Unchanged code; single transaction for load+effective keys; scoped authorization fails closed; concurrent race bounded to one in-flight request (accepted residual T-26). |
| 13 | TM-01..TM-04 in code review | **Verified and closed** | Production unchanged since cycle 1/2; TM-01 payload-based full-graph recopy, TM-02 pinned refusal matrix, TM-03 reserved keys rejected before VP/audit, TM-04 empty target set = one no-target call and real-VP `containsAny` 5/5 verified live. Local TM-01..TM-04 tests re-run green in the fresh security suite. |

## Checks performed (fresh, this checkout, digest `2f8e25fc`)

| Check | Result |
|---|---|
| `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest scope-order-reads-to-assigned-customers` (before and after) | PASS — `2f8e25fc66ebc1a9bad11aef12cd400b55825bfdd7363a4669a334f2e8123fb6` both times |
| `git diff --name-only 0c3e6ab9..HEAD -- services packages contracts infra apps agents` | empty — no production/infra/contract/UI change since cycle 2 |
| `git diff --name-only cbe3cf81..HEAD -- scripts tests docs design.md contracts services apps agents packages` | only `scripts/smoke_scope_order_reads.py` (test tooling) |
| `git diff --name-only 0c3e6ab9..HEAD -- uv.lock package.json package-lock.json pyproject.toml '**/pyproject.toml' '**/package.json' '**/package-lock.json'` | empty — lockfiles unchanged |
| `npx openspec validate scope-order-reads-to-assigned-customers --strict` | PASS — change is valid |
| `software-factory validation check scope-order-reads-to-assigned-customers` | SKIP — CLI permission denied (`permission.rejected`); receipt `46aad894-4cc6-4f60-85cb-3b67d33dc238:1` confirmed in test-report and log |
| `.venv/bin/python scripts/smoke_scope_order_reads.py --self-check` | PASS — exit 0, 56 PASS lines / 0 FAIL (includes 3 CR-6 controls and CR-10 control) |
| `uv run pytest tests/security/test_scope_order_reads_to_assigned_customers.py tests/security/test_product_ordering_security.py tests/security/test_service_ordering_security.py -q` | PASS — 244 passed, 73 warnings |
| `uv run pytest tests/contract/test_scope_order_reads_to_assigned_customers.py -q` | PASS — 45 passed |
| `uv run ruff check scripts/smoke_scope_order_reads.py tests/integration/test_scope_order_reads_to_assigned_customers.py tests/integration/test_product_ordering_dev.py tests/integration/test_service_ordering_dev.py` | PASS — all checks passed |
| `uv run ruff format --check scripts/smoke_scope_order_reads.py tests/integration/test_scope_order_reads_to_assigned_customers.py` | PASS — 2 files already formatted |
| `npm test --workspace @galaxy/infra -- test/identity-stack.test.ts test/product-ordering-stack.test.ts test/service-ordering-stack.test.ts test/identity-access-stack.test.ts` | PASS — 4 suites / 151 tests |
| `npm run synth --workspace @galaxy/infra` | PASS — exit 0, cdk-nag clean (no findings) |
| `npm audit --omit=dev` | PASS — 0 vulnerabilities |
| `uv export --frozen --no-hashes --all-packages` + `uvx --python 3.13 pip-audit --requirement … --no-deps` | 1 pre-existing advisory (`pillow 13.0.0` CVE-2026-137940); no change-introduced finding; lockfiles unchanged |
| Secret grep over smoke script, scope tests, runbook, demo and design | PASS — no literal secrets/tokens/passwords; only secret names/placeholders and parameter names |
| Static review of CR-6/CR-10 smoke delta (admin 404 classification, PM 404 TMF-error/no-data/no-count assertions, out-of-scope 200 leak still fails, self-check controls, read-only GET, URL guard, AST guard, token handling) | PASS — SV-1 verified fixed; no weakening |
| Test-report refresh review (wording, honesty, no sensitive data, warnings note, open advisories) | PASS — SV-2 verified fixed |
| Docs/design wording vs CR-6/CR-10 | PASS with advisory SV-3 — runbook Portal statements match; self-check line count 51 stale |
| Board threads m-4901, m-4902 | PASS — show/read; replies m-4923/m-4924 posted (verify/close refused for message-kind threads); m-4925 posted for SV-3 |

## Threat-model mitigations verified

**Yes** for every applicable mitigation (unchanged from cycle 1/2 and
re-verified by fresh suites and the delta review): fail-closed gate + record
decisions for all eight reads; PM/PGM scoping via projection + `containsAny`;
no-customer and out-of-scope denial 403 with no data/count; `productOrderId`
filter uniform 403; mixed-role precedence; unchanged `auditRecord`
authorization; success reads write no audit, denial/503 rows carry
actor/target/correlation id; parameterized SQL only; owner-only projection with
service-ordering read-only join; unchanged PATCH mass-assignment guard; no new
secret/env/IAM/resource/outbound call/agent; no callback/webhook/prompt-injection
surface. Test tooling added only read-only GET probes to the URL-guarded
product-ordering host and now asserts spec-correct 404 TMF-error-only refusal
for unknown linked ids without accepting 200/403. Live evidence recorded: real-VP
`containsAny` 5/5, live cloud suite 12/12, projection 132 own / 0 inherited,
backfill idempotence. T-21..T-23 remain N/A (no callback, connector/outbound
call, or agent surface added).

## Residual risks (accepted/recorded)

1. Spec-driven residuals unchanged: existence oracle 403 vs 404; unrestricted
   users holding none of the scoped roles; broad `orderReadClient` over the
   unchanged audiences; shared-cluster `DbConnectAdmin` write isolation by code
   ownership (AST guard test) + read-only service-ordering join; no
   success-read audit; Portal `relatedParty`-patch limitation; backfill bounds;
   read-time scope timing; policy-store validation OFF; non-order config reads
   auth-only.
2. TM-04 fallback created as a code constant but not deployed in the permits;
   not invoked (containsAny verified live 5/5).
3. **Final post-CR-6 live smoke re-run pending Stage 11:** CR-6/CR-10 are fixed
   and self-checked; the first live smoke recorded TM-04 5/5 + projection/backfill
   and surfaced D1–D4; the post-fix live smoke re-run (real VP, real DSQL,
   dynamic counts, CR-6 unknown-404 Portal classification, CR-10 scoped state
   total, baseline-adjusted live p50/p95) is the operator gate.
4. **Dev fixture drift:** counts are live-derived; docs require reading live
   totals; Portal dev fixture has no customer-a umbrella/child orders
   (umbrella/child scenario covered by fixtures).
5. **Test-fixture residual (CR-7 advisory):** the async service-ordering
   consumer can create a late service order after cloud-suite DSQL cleanup
   (4 rows from the e7c0b220 refresh removed via admin DSQL; 10 across
   refreshes); test-only, no credential/PII/security impact.
6. **Transient dev capacity:** cloud suite final runs pass 12/12 after
   recorded throttle re-runs; no product defect.
7. Pre-existing `pillow 13.0.0` CVE-2026-137940 (unchanged lockfile; agent/ADK
   transitive dependency, not this change).
8. Advisory SV-3 (runbook self-check `PASS` line count 51 vs current 56,
   owner tech-writer, message m-4925) — wording only; carried code-review
   advisories CR-1..CR-4, CR-7, CR-8 are non-security follow-ups.
