# Security review: scope-order-reads-to-assigned-customers (code, cycle 2)

Mode: `code` (after tests pass) — **cycle 2** after the Stage 11 deploy finding
D1–D4 fix round. Cycle 1 (PASS at implementation digest `9f1b9edd`) is
superseded by this report; the production security surface is unchanged since
cycle 1.

Inputs reviewed this cycle: `factory/threat-model.md` (all STRIDE rows, Galaxy
checks, build-verification points §8), `factory/deploy-report.md` (D1–D4, live
evidence, TM-04 real-VP `containsAny` 5/5, projection/backfill), final
`factory/test-report.md`, `factory/log.md`, tasks.md, specs/**, updated
`design.md` (D1/D2/D4 + CR-5 alignment), contracts 1.5.0 / 1.1.0,
`scripts/smoke_scope_order_reads.py`, the three dev integration suites
(`tests/integration/test_scope_order_reads_to_assigned_customers.py`,
`test_product_ordering_dev.py`, `test_service_ordering_dev.py`),
`docs/runbooks/scope-order-reads-to-assigned-customers.md`,
`docs/demo/scope-order-reads-to-assigned-customers.md`, board decision m-4883,
and the deltas `0c3e6ab9..HEAD` (fix round, HEAD `cbe3cf81`) and
`f2c3262e..HEAD` (whole change).

## Verdict

**PASS.** No blocker or major security defect. Two minor advisory findings
(SV-1, SV-2 — test-tooling/record wording, no security impact) are recorded
and posted as non-actionable board messages; they do not change the verdict.

- Implementation digest (verified before and after review):
  `e0bb5199291862784e8fa2e5cef91dba1ebf97d2b8bbeff602925427604430b7`
- Test run echoed from the assignment: `3131342c-7b4b-47dc-af40-b511a40e7a12:1`
- Validation: `npx openspec validate scope-order-reads-to-assigned-customers --strict` → PASS; evidence digest unchanged after review.
- Board: no open threads addressed to `security-reviewer` for this run. Advisory messages posted: m-4902 (SV-1 → devops-engineer), m-4901 (SV-2 → test-engineer).

## Findings

| Id | Severity | Disposition | Owner | File:line | Finding |
|---|---|---|---|---|---|
| SV-1 | minor | advisory | devops-engineer | `scripts/smoke_scope_order_reads.py:2236-2237`, `:1122` | **Smoke Portal leg treats unknown project-linked order ids as failures.** `_portal_linked_order_check` appends any milestone-linked order id absent from the admin-derived `effective_keys` to `unclassified`, and `portal_check_verdict` requires `not unclassified`, so unknown linked ids fail the Portal leg. Design.md:524 and the runbook §10 specify the Portal leg accepts spec-correct 200 in-scope / 403 out-of-scope-or-no-customer / 404 unknown; `factory/test-report.md:185` records current dev as 26 linked ids = 12 in-scope 200 + 14 unknown 404, so the next live smoke re-run would report `unclassified=14` instead of verifying the 404. **Fix guidance:** classify each linked id not found in admin reads with an admin `GET /productOrder/{id}` (404 → assert `galaxy-pm` also gets 404 TMF Error with no data/count and count it as unknown; other statuses fail) and add a self-check control for an unknown linked id. No security impact: the service still enforces 403/404/200 per spec (covered by security and cloud suites). |
| SV-2 | minor | advisory | test-engineer | `openspec/changes/scope-order-reads-to-assigned-customers/factory/test-report.md:114,203,209` | **Test-report wording is stale versus the deploy report on `containsAny`/live smoke.** Those lines still say real-Verified-Permissions `containsAny` / live smoke are pending / "smoke live not run", while `factory/deploy-report.md` records the 2026-12-30 live smoke run with TM-04 real-VP `containsAny` **5/5 PASS** (fallback not invoked) and only the post-D1–D4 live smoke re-run pending; runbook §9 and `design.md:1192` record the 5/5 PASS. Wording only and conservative (understates verification, never overstates), so no security finding. **Fix guidance:** align test-report wording on the next refresh. |

No other findings. The pre-build threat-model advisories TM-01..TM-04 remain
closed (verified in cycle 1 and unchanged by the fix round).

## Fix-round delta security assessment (`0c3e6ab9..HEAD`)

`git diff --name-only 0c3e6ab9..HEAD` touches only
`scripts/smoke_scope_order_reads.py`, the three dev integration tests,
`docs/runbook`, `docs/demo`, `design.md`, `factory/{deploy-report,log,test-report}.md`
and `.opencode/board/messages/**`. **No production service, package, infra,
contract, spec or UI file changed** (`git diff --name-only 0c3e6ab9..HEAD --
services packages infra contracts apps agents` is empty). The cycle-1 security
verification therefore still applies to the delivered code; the fix-round
artifacts were reviewed for new security risk:

- **Smoke script (`scripts/smoke_scope_order_reads.py`):**
  - *Secrets/tokens:* tokens come from Secrets Manager / `--*-token` / Cognito
    sign-in at run time (`resolve_tokens`, `_sign_in`, `_client_credentials_token`);
    secrets and passwords are never printed, logged or placed in error text
    (errors include only exception class names/HTTP status; token values are
    never echoed). Output lines contain statuses, counts, dev order ids and
    secret names only. No new secret/env/IAM/KMS.
  - *URL guard intact:* `validate_api_url` (lines 547-563) enforces `https`
    plus `*.execute-api.us-east-2.amazonaws.com` unless the operator's local
    `--allow-url` flag is passed; self-check covers the guard. The cloud
    integration suite keeps the same guard over every resolved endpoint
    (`scope_config`, `ALLOWED_HOST_SUFFIX`).
  - *Read-only AWS/DSQL:* calls are `verifiedpermissions.is_authorized`,
    `cloudformation.describe_stack_resources`, `lambda.list_functions`,
    `lambda.get_function_configuration`, `secretsmanager.get_secret_value`,
    `cognito-idp.initiate_auth`, and DSQL `SELECT` queries
    (`projection_counts`, `service_customer_distribution`). No deploy,
    destroy, teardown, stack mutation, write SQL or shell execution. The
    static AST self-check rejects `subprocess`/`pty`/`shlex`/`os.system`,
    deploy/destroy/teardown calls and `shell=True`; fresh `--self-check` exit 0
    passes it. No new outbound host beyond the guarded API hosts, Cognito
    token endpoint from stack outputs, and AWS SDK endpoints.
  - *D3 Lambda lookup:* selects the ordering API functions from CloudFormation
    stack resources with a CDK 64-character-truncation-tolerant name fallback
    and `list_functions`/`get_function_configuration`; it only reads env maps
    and asserts `GALAXY_POLICY_FORCE_FAIL` and `GALAXY_CEDAR_TARGET_ANY_MODE`
    are absent on both API functions. No write path. The live self-check output
    resolved both truncated function names.
  - *D1 dynamic expectations:* all counts are derived from admin reads and the
    projection; assertions are not weakened: PM collection totals equal the
    admin-derived `customer-a` subset and every PM item must contain
    `customer-a`; `po-a` 200; `po-b` 403 checked with `refusal_problems`
    including `po_b` and `customer-b` forbidden substrings; `po-n` 403 with no
    order data; service scope derived from each service order's originating
    product order's current customer references; projection own/inherited rows
    derived from admin state and reconciled against DSQL; unrestricted/Client
    totals equal all orders; `auditRecord` PM 403 / orderOperations 200;
    `productOrderId` filter refusal and `productOrderId` oracle remain in the
    cloud suite. No policy/scope assertion relaxed.
  - *D2 Portal classification:* classifies each linked order from admin-derived
    effective customer keys; asserts 200 (and id echo) for in-scope orders,
    403 TMF Error with `refusal_problems` (including the order id substring)
    for out-of-scope/no-customer orders. (The unknown-404 gap is SV-1 above.)
  - *D4 performance:* baseline is an unauthenticated 401 probe to the same
    ordering API host (no token; same-run, 1 warm-up + ≥30 samples), adjusted
    `max(0, sample − baseline_p50)`; raw/baseline/adjusted recorded. No
    security-relevant assertion removed.
- **Cloud integration suite (`tests/integration/test_scope_order_reads_to_assigned_customers.py`):**
  - Temporary Cognito users (`scope-it-*-<run_id>`) are created with
    `MessageAction="SUPPRESS"` and an `@example.internal` email, per-run
    password held only in memory, added to groups and removed on teardown
    (`admin_delete_user`); no password/token appears in prints or assertion
    messages (the single `print` reports project id and counts).
  - Fixture cleanup removes temporary customer assignments, program
    assignments (parameterized insert/delete on the shared DSQL cluster),
    temporary role assignments, throwaway product/service orders, cancellations,
    relationships, decomposition rows, outbox rows, audit rows and projection
    rows via parameterized admin DSQL; seeded `galaxy-pm` role change and
    pm-b assignment change are restored in `finally`. Test-report notes one
    pre-existing test-fixture race (async consumer can create a late service
    order after cleanup; 6 orphan test rows were removed via admin DSQL) — no
    credential/PII leak and no product defect.
  - Dynamic expectations still assert the spec: PM product/service totals
    equal live admin-derived assigned-customer subsets and every row is in
    scope; `po-a`/`so-a` 200; other-customer/no-customer reads 403 TMF `Error`
    with keys subset, no count headers, no order id/`relatedParty` in body;
    unknown id 404; transactional revision inheritance 200/403 and counted in
    `state=inProgress` total; product-order `PATCH relatedParty` moves product
    and service orders; service-order-only PATCH does not move scope;
    `productOrderId` filter in-scope 200, out-of-scope and unknown identical
    403 with no count; Portal-linked orders classified and asserted 200/403/404
    per order; `auditRecord` PM 403, orderOperations/integrationEngineer 200,
    machine 403; `GALAXY_POLICY_FORCE_FAIL` absent from ordering Lambdas.
    `test_product_ordering_dev.py` and `test_service_ordering_dev.py` PM-read
    legs derive expectations from admin state and keep the per-customer
    assertion (`"customer-a" in refs`, spec-correct for multi-customer orders;
    the service leg still asserts the no-customer order it created is absent).
- **Docs/design:** runbook and demo contain no literal secrets, passwords or
  tokens (shell variable placeholders and seed secret names only; dev ids are
  non-production seed ids), record the 2026-12-29 baseline vs 2026-12-30
  measured drift, describe live-derived expectations, record real-VP
  `containsAny` 5/5 PASS with the fallback not invoked, label performance as
  baseline-adjusted, and leave the final live smoke re-run pending rather than
  claiming it passed. `design.md` D1/D2/D4 and CR-5 wording matches delivered
  behavior (dynamic dev expectations, Portal per-order 200/403/404 with dev
  fixture limitation, baseline-adjusted latency definition, cloud-suite path,
  14-file unchanged service-ordering bundle, `containsAny` 5/5 recorded).

## Threat-model build-verification points (§8) — cycle-2 status

| # | Point | Result | Evidence |
|---|---|---|---|
| 1 | Cedar text and schema | **Verified (unchanged)** | No production file changed in the fix round; cycle-1 verification stands: five additive permits + two schema actions + three entity types in `infra/lib/identity-stack.ts` byte-identical to design, `validationSettings.mode: OFF`, four unrestricted-role negations, `containsAny(context.targetCustomers)`, `principal is User`/`Client` guards, existing permits unchanged. Infra jest re-run: 4 suites / 151 tests pass. |
| 2 | Real-Verified-Permissions smoke | **Verified live (5/5); final smoke re-run pending** | Deploy report records the 2026-12-30 live smoke TM-04 real-VP `containsAny` 5/5 PASS: assigned multi-customer target set ALLOW, disjoint DENY, empty target set DENY, mixed-role ALLOW, Client ALLOW; `_CONTAINS_ANY = False` fallback **not invoked**. Runbook §9 and `design.md:1192` match. The post-D1–D4 live smoke re-run remains the Stage 11 operator gate. |
| 3 | Handler order and counts | **Verified (unchanged)** | Production handlers untouched since cycle 1; fresh security 244 pass and contract 45 pass reconfirm parse/validate (0 VP calls) → collection gate → load + effective keys in one transaction → record decision with `targetCustomers`; VP counts 1/2/0. |
| 4 | Refusal integrity | **Verified (unchanged + live)** | Fresh security suites 244 pass (refusal body TMF-only, no order data/counts, correlation echo, audit rows, success writes none). Live cloud suite (12/12) and first live smoke confirm 403 TMF `Error`, no data/count for `po-b`/`po-n`, `auditRecord` PM 403/ops 200. |
| 5 | SQL and projection | **Verified (unchanged + live)** | Production SQL unchanged since cycle 1 (parameterized, fixed literals, `ANY(%s)` scope predicate; service-ordering read-only projection). Live dev: `product_order_customer` 132 own / 0 inherited / 132 total, matching admin-derived customer-bearing orders (132); backfill read-only re-run would insert 0 rows (idempotent). |
| 6 | Migrations | **Verified (unchanged + live)** | Migrations 0037–0040 byte-identical to bundle (unchanged); live `schema_migrations` has all four applied once; backfill would insert 0 rows on re-run. Bundle tests unchanged (13/11). |
| 7 | Logs and secrets | **Verified** | No new secret/env/IAM/KMS; changed files secret grep clean (only pre-existing unchanged secret ARNs in `identity-stack.ts`); smoke script/integration tests/docs contain no literal secrets or tokens; refusal logs carry action/target/principal/correlation id only; no customer keys/order payload logged. |
| 8 | Dependencies | **Verified (unchanged)** | `npm audit --omit=dev` 0 vulnerabilities; `uvx pip-audit` on frozen workspace lock export reports only the pre-existing `pillow 13.0.0` CVE-2026-137940 (transitive agent/ADK dependency; lockfiles untouched by the change and fix round). No new dependency. |
| 9 | Infra | **Verified (unchanged)** | Fix round changed no infra; `npm run synth --workspace @galaxy/infra` exit 0, cdk-nag clean (no findings), no new resources/acknowledgments. Infra jest 151 pass; no `GALAXY_POLICY_FORCE_FAIL`/`GALAXY_CEDAR_TARGET_ANY_MODE` on the deployed ordering API functions (live check in first smoke and `GALAXY_POLICY_FORCE_FAIL` cloud test). |
| 10 | Frontend | **N/A / Verified** | No UI file changed in the change or fix round; no token storage or unsafe HTML change. |
| 11 | Tests and traceability | **Verified (fresh + live)** | Fresh local: security suites 244 passed, contract scope suite 45 passed, infra 151 passed, ruff check/format clean, openspec strict valid, smoke `--self-check` exit 0 (51 PASS lines). Test report final refresh: every spec scenario mapped, 0 unmapped/0 failing; cloud-gated dev suite final run **12 passed** (74.13 s) on live dev, with a recorded transient first attempt (5 failures from 10 Lambda throttles at dev concurrency 10; the 5 passed on re-run, then full suite passed). |
| 12 | DSQL snapshot consistency | **Verified, wording bounded** | Unchanged code; single transaction for load+effective keys; scoped authorization fails closed; any concurrent race bounded to one in-flight request (accepted residual T-26). |
| 13 | TM-01..TM-04 in code review | **Verified and closed** | Production unchanged since cycle 1: TM-01 payload-based full-graph recopy (zero-row revisions, visited set, no depth cap); TM-02 refusal-status matrix pinned (handler-side scope 503 no audit, authorize directory failure 503 + `request.unavailable`, `record_denial`/audit failure contained 500); TM-03 reserved keys rejected before VP/audit, dedicated keys authoritative; TM-04 empty target set = one no-target call, no `""` sentinel, non-empty assignment keys, real-VP `containsAny` 5/5 verified live. Local TM-01..TM-04 tests re-run green; cloud revision/Portal/filter legs passed live. |

## Checks performed (fresh, this checkout)

| Check | Result |
|---|---|
| `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest scope-order-reads-to-assigned-customers` (before and after) | PASS — `e0bb5199291862784e8fa2e5cef91dba1ebf97d2b8bbeff602925427604430b7` both times |
| `git diff --name-only 0c3e6ab9..HEAD -- services packages infra contracts apps agents` | empty — no production/infra/contract/UI change in fix round |
| `npx openspec validate scope-order-reads-to-assigned-customers --strict` | PASS |
| `.venv/bin/python scripts/smoke_scope_order_reads.py --self-check` | PASS — exit 0, 51 PASS lines (36 legs + 15 controls) |
| `uv run pytest tests/security/test_scope_order_reads_to_assigned_customers.py tests/security/test_product_ordering_security.py tests/security/test_service_ordering_security.py -q` | PASS — 244 passed |
| `uv run pytest tests/contract/test_scope_order_reads_to_assigned_customers.py -q` | PASS — 45 passed |
| `uv run ruff check scripts/smoke_scope_order_reads.py tests/integration/test_scope_order_reads_to_assigned_customers.py tests/integration/test_product_ordering_dev.py tests/integration/test_service_ordering_dev.py` | PASS — all checks passed |
| `uv run ruff format --check scripts/smoke_scope_order_reads.py tests/integration/test_scope_order_reads_to_assigned_customers.py` | PASS — 2 files already formatted |
| `npm test --workspace @galaxy/infra -- test/identity-stack.test.ts test/product-ordering-stack.test.ts test/service-ordering-stack.test.ts test/identity-access-stack.test.ts` | PASS — 4 suites / 151 tests |
| `npm run synth --workspace @galaxy/infra` | PASS — exit 0, cdk-nag clean, no findings |
| `npm audit --omit=dev` | PASS — 0 vulnerabilities |
| `uvx pip-audit` on frozen workspace lock export | 1 pre-existing advisory (`pillow 13.0.0` CVE-2026-137940); no change-introduced finding |
| Static review of fix-round diff (smoke script secrets/tokens/URL guard/read-only AWS calls/AST guard/dynamic assertions/Portal classification; integration cleanup/temp users/assertions; docs/design wording) | PASS — with advisory SV-1/SV-2 |

## Threat-model mitigations verified

**Yes** for every applicable mitigation (unchanged from cycle 1 and re-verified
by fresh suites and the fix-round review): fail-closed gate + record decisions
for all eight reads; PM/PGM scoping via projection + `containsAny`; no-customer
and out-of-scope denial 403 with no data/count; `productOrderId` filter
uniform 403; mixed-role precedence; unchanged `auditRecord` authorization;
success reads write no audit, denial/503 rows carry actor/target/correlation
id; parameterized SQL only; owner-only projection with service-ordering
read-only join; unchanged PATCH mass-assignment guard; no new secret/env/IAM/
resource/outbound call/agent; no callback/webhook/prompt-injection surface.
Live evidence now adds real-VP `containsAny` 5/5, live cloud suite 12/12,
projection 132 own / 0 inherited, and backfill idempotence. T-21..T-23 remain
N/A (no callback, connector/outbound call, or agent surface added).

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
3. **Final live smoke re-run pending Stage 11:** D1–D4 fixes are in the smoke
   script/tests/docs and the self-check passes; the first live smoke recorded
   TM-04 5/5 + projection/backfill, exit 1 on D1–D4. The re-run is the operator
   gate.
4. **Dev fixture drift:** counts are live-derived (2026-12-29 baseline 384/100/
   121 vs 2026-12-30 measured 395/185/132 own/0 inherited); docs instruct
   reading live totals; Portal dev fixture has no customer-a umbrella/child
   orders (umbrella/child scenario covered by fixtures).
5. **Test-fixture residual:** the async service-ordering consumer can create a
   late service order after cloud-suite DSQL cleanup (6 orphan test rows
   removed via admin DSQL); test-only, no credential/PII/security impact.
6. **Transient dev capacity:** cloud suite first attempt hit 5 admin-list 503s
   from 10 Lambda throttles at dev concurrency limit 10; re-run and final
   suite passed 12/12; no product defect.
7. Pre-existing `pillow 13.0.0` CVE-2026-137940 (unchanged lockfile; not this
   change); advisory SV-1 (smoke Portal unknown-404 classification) and SV-2
   (test-report stale `containsAny` wording) are non-blocking test-tooling/
   record issues.
