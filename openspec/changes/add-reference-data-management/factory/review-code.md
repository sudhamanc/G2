# Code review: add-reference-data-management

Verdict: **PASS** (minor/nit findings only — listed for follow-up; no blocker or major defect)

Reviewed: 2026-12-16 · reviewer: code-reviewer · git `main` @ `c80a0ae9`
Scope: the committed backend implementation — `packages/py-common` catch-all
validator, the `product-catalog` / `service-catalog` `referenceData` registries
(migrations `0008`–`0010` / `0022`–`0024`), the router dispatch, the events
modules, and the contract surfaces in `contracts/openapi/{product-catalog,service-catalog}.yaml`
+ `contracts/asyncapi/*.yaml`. Inputs: `proposal.md`, `specs/**`, `design.md`,
`tasks.md`, `factory/threat-model.md`, `factory/test-report.md` (PASS).
Independent verification: re-ran `packages/py-common/tests/test_reference_data.py`
(59 passed), `services/product-catalog/tests/test_product_catalog_reference_data.py`
(43 passed), `services/service-catalog/tests/test_service_catalog_reference_data.py`
(41 passed), `tests/integration/test_reference_data_local.py` (17 passed) —
all green, matching the test report.

**Out of scope of this review (tasks pending, not defects):** 1.3 (api-clients
regeneration), 4.1/4.2 (Studio screens), 5.1 (Cedar `manageReferenceData`
policies), 6.3 (gated e2e), 7.x (docs), 8.x (deploy). Until 5.1 lands, every
mutation fails closed with 403 (Cedar implicit deny) — safe by construction.

## Summary

The implementation is a faithful, high-quality build of the design. The
OM-CAT-19 catch-all rule is one shared `py-common` validator with the F-1
normalization (NFKC + Cc/Cf strip + trim + casefold, comparison-only so the
case-sensitive `UNIQUE (type, code)` is unaffected), enforced at create and
patch in both components. Retire-never-delete is structural: no DELETE route in
either contract or router, no DELETE statement in either module, plus a
source-grep test. The transactional outbox (row written in the same DSQL
transaction, published after commit, sweeper recovery) gives exactly one event
per create/retirement and zero for every rejection — pinned by tests. The
guarded retirement update (`WHERE status = 'active'`) makes concurrent retire
races effect-free. All three threat-model findings (F-1 unicode, F-2 bounds,
F-3 charset) are folded in and pinned. Migrations follow every DSQL rule
(text+CHECK enums, `CREATE INDEX ASYNC`, one statement per file, jsonb never
indexed, parameterized SQL). The contracts are thorough (closed payloads,
pinned patterns, complete error-model examples; DEF-1 fixed in `0e4edb50`).
Tests are behavior-based, not implementation-shaped. Six minor/nit follow-ups
are posted to the board (m-1954, m-1955, m-1957, m-1958, m-1960, m-1961,
m-1962); none blocks release.

## Findings

### RC-1 — minor — collection `ORDER BY created_at` has no deterministic tiebreaker

- **File:** `services/product-catalog/src/product_catalog/reference_data.py:181`,
  `services/service-catalog/src/service_catalog/reference_data.py:175`
- **Problem:** `_LIST_ORDER_BY = " ORDER BY created_at"` with no secondary key.
  `now()` is the transaction-start timestamp, so rows inserted in one
  transaction share `created_at`; offset/limit paging over equal timestamps is
  not stable — a page boundary can shift between requests, duplicating or
  skipping entries.
- **Why it matters:** TMF630 paging should be deterministic; a consumer
  paginating the registry (or a future consumer enforcing active-only
  references over pages) can silently miss entries.
- **Fix:** `ORDER BY created_at, id` in both modules; add a paging test with
  equal timestamps.
- **Owner:** backend-developer · **Board:** m-1954

### RC-2 — nit — product-catalog patch docstring states the wrong detection order

- **File:** `services/product-catalog/src/product_catalog/reference_data.py:24-27`
- **Problem:** the docstring says "immutable `type`/`code` → `null` values →
  closed allow-list", but the code checks null values first (~line 700), then
  immutable fields (~710), then the allow-list via Pydantic (~720). The
  service-catalog mirror docstring (line 26) states the code's actual order.
- **Why it matters:** the detection order is a pinned contract behavior; the
  docstring is the first thing a maintainer reads and it contradicts the code.
- **Fix:** correct the product-catalog docstring to null → immutable →
  allow-list.
- **Owner:** backend-developer · **Board:** m-1955

### RC-3 — nit — pinned PATCH detection order is ambiguous for mixed payloads

- **File:** `contracts/openapi/product-catalog.yaml` (`patchReferenceData`
  description, ~line 806), `design.md` › Data model › State machine
- **Problem:** the pin reads "(1) key allow-list / `null` values → 400;
  (2) immutable `type`/`code` → 400". `type`/`code` are outside the allow-list,
  so a literal step-1-first reading would catch them with the generic
  unknown-key message and step 2 could never fire. The delivered code
  (both catalogs) resolves this consistently — null → immutable (dedicated
  message) → other unknown keys — the only coherent reading, matching the
  contract's `immutableKey` example. But no test pins the mixed case (payload
  carrying both an unknown key and an immutable key).
- **Why it matters:** the resolution is correct but unpinned; a future
  "cleanup" could reorder the checks and change which key a 400 names.
- **Fix:** clarify the contract/design wording ("unknown keys other than
  `type`/`code`") and add one pinning test per catalog.
- **Owner:** technical-designer (wording) + backend-developer (test) ·
  **Board:** m-1957

### RC-4 — nit — `retire_entry` rowcount default is optimistic

- **File:** `services/product-catalog/src/product_catalog/reference_data.py:358`,
  `services/service-catalog/src/service_catalog/reference_data.py:350`
- **Problem:** `int(getattr(result, "rowcount", 1))` — an executor without
  `rowcount` would be assumed to have retired the entry, writing an outbox
  event for an update that may not have applied.
- **Why it matters:** unreachable today (psycopg and the fakes always expose
  `rowcount`), but the guard's purpose is race-safety and the fail-safe
  direction is "no event" (rowcount 0 → 200 no-op).
- **Fix:** default to 0, or drop the `getattr` default so a missing rowcount
  raises.
- **Owner:** backend-developer · **Board:** m-1958

### RC-5 — nit — the two `_correlation_id()` mirrors diverge

- **File:** `services/product-catalog/src/product_catalog/reference_data.py:537-539`
  (returns `""`), `services/service-catalog/src/service_catalog/reference_data.py:498-499`
  (falls back to `new_correlation_id()`)
- **Problem:** unreachable in production (both routers resolve or generate a
  correlation id before dispatch), but the mirrors should be identical and an
  empty `correlationid` extension would violate the envelope invariant if it
  ever became reachable.
- **Fix:** make product-catalog fall back to `new_correlation_id()` like its
  mirror.
- **Owner:** backend-developer · **Board:** m-1960

### RC-6 — nit — `create_entry`'s `load_entry(...) or {}` would surface as a diagnostic-free 500

- **File:** `services/product-catalog/src/product_catalog/reference_data.py:347`,
  `services/service-catalog/src/service_catalog/reference_data.py:339`
- **Problem:** the post-INSERT reload cannot miss (same transaction), but if it
  ever did, `entry_to_resource` raises `KeyError` → contained 500 with no
  diagnostic.
- **Fix:** raise an explicit internal error (or a logged 500) instead of the
  silent empty dict.
- **Owner:** backend-developer · **Board:** m-1961

### RC-7 — nit — gated e2e row/status testids use the entry CODE, not the design's `{id}` convention

- **File:** `tests/e2e/reference-data.spec.ts:92-95` (and the retire case)
- **Problem:** `getByTestId("reference-data-row-SITE_ACCESS_DENIED")` /
  `-status-...` — the design › UI pins `reference-data-row-{id}` /
  `reference-data-status-{id}` where `{id}` is the entry UUID. The suite is
  correctly gated (apps/studio absent) and the test report already flags
  re-verification when 4.1/4.2 land.
- **Fix:** resolve the row by code via a data attribute and assert the
  id-based testid separately, or amend the convention when the UI lands.
- **Owner:** test-engineer · **Board:** m-1962

## Observations (not findings)

- **Migration tests are parse-level + FakeExecutor**, not applied to a real
  DSQL container (the test report is explicit; task 2.1's verify wording said
  "local DSQL container"). The DDL follows the delivered `0001` pattern
  (`gen_random_uuid()`, text+CHECK, `CREATE INDEX ASYNC`) and will be applied
  to real DSQL at deploy (task 8.1, ledger-checked). Acceptable.
- **`_parse_fields`/`_apply_fields` are re-implemented in the product-catalog
  module** (~40 lines) instead of reusing `specifications.parse_fields` —
  justified: the delivered function is hard-coded to the productSpecification
  allow-list, and the service-catalog `web.parse_fields` shows the
  parameterized form. Minor duplication across two deployables that the design
  explicitly mirrors; no action.
- **Content edits on retired entries are allowed** (the content UPDATE carries
  no status guard). Neither the specs nor the design prohibit it — the state
  machine pins only status transitions. Noted so it is a conscious choice, not
  an oversight.

## What was done well

- **One rule, one implementation:** OM-CAT-19 is a single shared `py-common`
  validator with the F-1 normalization applied comparison-only — stored values
  untouched, so case-sensitive uniqueness and case-insensitive catch-all
  matching coexist correctly. The env override is read per call and normalized
  like inputs.
- **Retire-never-delete is structural, not conventional:** no DELETE route in
  contract or router, no DELETE statement in the modules, and a source-grep
  test enforcing it.
- **Race-safe by construction:** `UNIQUE (type, code)` arbitrates concurrent
  creates (23505 → 409 naming the existing entry); the guarded retirement
  update makes concurrent retire effect-free (rowcount 0 → 200 no-op, no
  second event) — both pinned by tests that simulate the race.
- **Transactional outbox discipline:** row + state change commit atomically;
  publish after commit never affects the response; `assert_no_secrets` guards
  the full envelope; exactly-one/zero event counts are asserted per path.
- **Fail-closed authorization everywhere:** one Cedar decision per mutation
  before any load; deny → 403 + audit; VP outage → 503, never allow; reads
  auth-only per D5.
- **Tests assert behavior:** real `psycopg.errors.UniqueViolation` through the
  fake, monkeypatched rowcount races, detection-order pins, parameterized-SQL
  checks, no-print/no-DELETE source checks, moto-backed idempotency
  (replay, failure-does-not-consume, principal scoping, secret-leak
  fail-closed).
- **Threat-model findings fully folded:** F-1 (unicode variants rejected),
  F-2 (description ≤ 2000 in contract + DDL CHECK; attributes 16 KB serialized
  cap at the Pydantic boundary), F-3 (code charset pinned in contract +
  Pydantic).

---

# Incremental review: task 5.1 — additive manageReferenceData Cedar policies

Verdict: **PASS (with note)** — reviewed 2026-12-19 · commit `28f87ccb` ·
board thread m-2280 (devops-engineer review-request).

Scope: the task-5.1 diff only — `infra/lib/product-catalog-stack.ts`
(+`ProductCatalogManageReferenceData`), `infra/lib/service-catalog-stack.ts`
(+`ServiceCatalogManageReferenceData`), the two stack-test count pins and the
new statement pins, `tasks.md` 5.1 ticked. The prior review's findings
(RC-1..RC-7) are unchanged follow-ups owned by other agents; none touched by
this diff.

## Verification

1. **Statement text — byte-identical to design › Security and IAM.** The
   synthesized templates (cdk.out, post-commit) carry exactly
   `permit(principal, action == GalaxyIdentity::Action::"manageReferenceData", resource) when { principal is User && (principal.roles.contains("admin") || principal.roles.contains("order-operations")) };`
   in both stacks — identical to the design's statement (the design's markdown
   line-wrapping is a formatting artifact; the task text is the single-line
   canonical form) and to the `manageInventoryAssignment` precedent shape.
   ICA-08 holds: `principal is User` only, no `Client::` anywhere; the new
   tests pin `principal is User`, both role gates and `not.toContain('Client::')`.
2. **Count pins 2→3 correct, masking nothing.** At `28f87ccb` each stack had
   exactly three VP policies (verified: `git show 28f87ccb` — 3
   `new verifiedpermissions.CfnPolicy` per stack, test pinned 3). The new
   tests additionally pin the statement contents, so the count pin is not the
   only guard. (The subsequent commit `d966ffb2` — a different change,
   add-catalog-effective-dates-and-promotion 9.1 — added two more policies
   and re-pinned 3→5; consistent, out of scope here.)
3. **Synth diff = exactly the two policy additions, zero IAM delta.** The
   commit's production-code change is purely the two additive CfnPolicy
   blocks (plus comments); no IAM construct, role, grant or wildcard is
   touched, so the template delta is necessarily the two
   `AWS::VerifiedPermissions::Policy` resources. Independently confirmed in
   the synthesized templates: the new resources carry only `aws:cdk:path`
   metadata — **no NagSuppressions, zero new cdk-nag acknowledgments** — and
   the stack tests pass at HEAD (re-ran both suites: 61/61 green).
4. **No CDK change for `GALAXY_REFERENCE_DATA_RESERVED_TOKENS`** — confirmed
   absent from the diff (per design › Configuration, optional env read per
   call).

## Note (not a finding against this commit)

The statement uses the **hyphenated `order-operations`** role name
(`product-catalog-stack.ts:184`, `service-catalog-stack.ts:149`). Per the
factory arbitration **m-2317** (option a — camelCase), the Cedar `roles`
attribute is the verbatim `cognito:groups` claim and the delivered Cognito
groups are `orderOperations` / `integrationEngineer`; the hyphenated form
matches no group, so the role-keyed permit **fails closed** for the intended
personas — a functional bug, not a security hole. The statement matches the
design byte-for-byte as required by task 5.1, but the design's role name is
**superseded by the m-2317 arbitration**: the dedicated platform-hygiene pass
(m-2317 scope item 2) must rename these usages to `orderOperations` **before
this change deploys** (task 8.1). The deploy gate must not be blocked on the
superseded name — it must be blocked on the hygiene pass landing.

```handoff
status: PASS
change: add-reference-data-management
stage: review-code
agent: code-reviewer
summary: Incremental review of task 5.1 (commit 28f87ccb): the two additive manageReferenceData Cedar policies are byte-identical to design › Security and IAM, the stack-test count pins 2→3 are correct and the new statement pins mask nothing, the synth delta is exactly the two CfnPolicy additions with zero IAM delta and zero new nag acknowledgments (both stack suites re-run green, 61/61). PASS-with-note: the statement uses the hyphenated order-operations role name, which per the m-2317 arbitration is the known fail-closed bug — the platform-hygiene pass must rename it to orderOperations before this change deploys (task 8.1); the deploy gate must not block on the superseded name. Prior review's RC-1..RC-7 minor/nit follow-ups stand unchanged.
artifacts:
  - openspec/changes/add-reference-data-management/factory/review-code.md
issues: []
next: factory
```
