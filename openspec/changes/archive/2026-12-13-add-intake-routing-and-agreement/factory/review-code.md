# Code review: add-intake-routing-and-agreement

**Re-review verdict (cycle 1, 2026-12-13): PASS.** All six findings (RC-IA-1..6)
are verified fixed in the code (details in the Re-review section below); the fix
diff introduces no new findings. Board threads m-1377..m-1382 verified + closed
by me as raiser. Original verdict below: **CHANGES_REQUESTED** (2 blockers,
1 major, 3 minor, 1 nit) — diff `cded622f..HEAD` (git `24e13805`).

---

## Re-review (cycle 1) — fix verification

Fix commits: devops `9f277c23` (RC-IA-1, RC-IA-4), backend `c9d73aa2`
(RC-IA-2), `a3c046b9` (RC-IA-3, RC-IA-5), `ee2c928c` (RC-IA-6); test-engineer
regression run `eb2a66e4` (report green, no regressions; contract-test comments
only — defect ids aligned to the board).

| Finding | Fix | Verified how |
|---|---|---|
| RC-IA-1 (blocker) | `9f277c23` | `services/integration-hub/migrations/0013-0015` now byte-identical in `infra/lambda/integration-hub-migrations/src/galaxy_integration_hub_migrations/sql/` (`diff -q` clean on all three); `EXPECTED_MIGRATION_COUNT` = 15 (test_migrations.py:46); the lambda's pytest is green (12 passed) including the parity test that failed at review. |
| RC-IA-2 (blocker) | `c9d73aa2` | `services/product-ordering/migrations/0019:7` now `ALTER TABLE ASYNC product_order VALIDATE CONSTRAINT ck_product_order_intake_path;` — the DSQL-supported grammar, matching hub 0015; the infra mirror is byte-identical (`diff` clean); the file comment documents the grammar. |
| RC-IA-3 (major) | `a3c046b9` | New `services/product-ordering/src/product_ordering/comparison.py`: `compare` returns `None` and `equals` returns `False` for an awareness-mismatched date-time pair (fail closed). Re-ran my review repro: routing no longer fires the rule (transactional default, no TypeError); validation raises 400 `ContractedValueViolation` instead of 500. Matrix tests for every operator/comparison (`test_comparison.py`, `test_routing.py::test_mixed_awareness_dates_are_incomparable_for_every_operator`, `test_validation.py::test_mixed_awareness_dates_are_violations_for_every_comparison`) + a repro regression test. |
| RC-IA-4 (minor) | `9f277c23` | Both runners: `_is_async_index_ddl` → `_is_async_ddl`, now matching `alter table async` as well as `create [unique] index async` (comment-aware stripping kept); `_wait_for_index_jobs` → `_wait_for_async_jobs`; the 0019 comment corrected. A failing validate job now fails the migration instead of being recorded as applied. |
| RC-IA-5 (minor) | `a3c046b9` | `routing.py:46` and `validation.py:35` import `as_datetime/compare/equals/is_number` from `comparison.py`; the verbatim copies are gone (grep clean). |
| RC-IA-6 (minor) | `ee2c928c` | `repository.py` extracted `_select_rules` (no COUNT); `list_active_routing_rules` and `list_active_contracted_value_rules` use it directly — one SELECT on the hot path; `_list_rules` (paginated collections) still counts for `X-Total-Count`. SQL stays fully parameterized. |

Re-ran everything after the fixes: product-ordering **539** passed (was 481;
+58 new comparison/routing/validation/repository tests), integration-hub **310**,
cpq-simulator **236**, the three changed security modules **125**, both migration
lambda suites **12 + 12**, ruff + `mypy --strict` clean on product-ordering src
(21 files). No new findings in the fix diff. TEST-AIR-1/2 (m-1365/m-1366) remain
pinned follow-ups as agreed; the build-2 (design data-model note) and build-3
(sibling runner copies) factory-owned follow-ups are outside this change.

---

---

## Summary

The change is well-built and remarkably faithful to its design: the routing
library is genuinely pure (no `eval`/`exec`, no I/O — verified by its own test),
the accept pipeline implements the corrected D14 (the `agreementReference` is
the trigger, not a rule match), D11's split (routing rejections **returned** so
`@idempotent` persists them; agreement/validation failures **raised** so the key
is not consumed) is implemented exactly as designed in both entries, the hub
substitution follows ADR-0018 to the letter (resolve → `quote(safe="")` →
substitute → SSRF-guard the fully-substituted URL; `missing-path-param`
non-retryable; wire shape untouched), the DSQL rules are respected
(parameterized SQL only, `text`+`CHECK` enums, `CREATE INDEX ASYNC`, opaque
jsonb never filtered), and the TMF630 conventions (paging headers, `fields=`
allow-lists, merge-patch with null rejection, closed payloads, TMF `Error`
reasons) match the 1.1.0 contracts. All three service suites (481 + 310 + 236)
and the 125 security tests of the changed packages pass; ruff/mypy --strict are
clean on the changed src; all 468 infra jest tests pass.

Three defects block, all in the deploy path or an edge-case crash path:

1. The hub's `kind`-CHECK-widening migrations (0013–0015) were never synced
   into the **deploy lambda bundle** — the bundle parity test fails today, and
   at deploy the `agreement-system` registry entry would be rejected by the
   still-narrow DSQL CHECK, breaking the entire agreement path.
2. product-ordering migration 0019 uses `ALTER TABLE <name> ASYNC VALIDATE
   CONSTRAINT` — not valid DSQL syntax (the documented form is
   `ALTER TABLE ASYNC <name> VALIDATE CONSTRAINT`; the hub's 0015 has it right).
   The byte-identical infra mirror fails the same way → the product-ordering
   migrations custom resource fails at deploy.
3. An offset-aware vs offset-naive datetime comparison in the shared comparison
   helpers raises an uncaught `TypeError` → **500** on the intake path, breaking
   both modules' documented fail-closed semantics (reproduced; valid contract
   inputs on both sides).

The two pinned minor test-stage defects (TEST-AIR-1 m-1365, TEST-AIR-2 m-1366)
are confirmed as reported — minor, no functional impact, correctly scoped
exclusions with deterministic pins — and **ride as follow-ups**, not blockers.

---

## Findings

### RC-IA-1 — blocker — hub migrations 0013–0015 missing from the deploy bundle

- **File:** `infra/lambda/integration-hub-migrations/src/galaxy_integration_hub_migrations/sql/` (bundle stops at `0012`); source of truth `services/integration-hub/migrations/0013_drop_hub_system_kind_check.sql`, `0014_add_hub_system_kind_check_agreement.sql`, `0015_validate_hub_system_kind_check.sql`
- **Problem:** the service-side migrations widening `hub_system.kind` to include
  `agreement` were never copied into the integration-hub migrations lambda
  bundle (the handoff's changed-file list confirms: only
  `lambda/product-ordering-migrations` was mirrored). The bundle's own parity
  test fails: `uv run pytest tests/test_migrations.py` in that lambda →
  `test_bundled_sql_is_byte_identical_to_service_migrations` FAILED
  ("migration file sets diverged", 0013/0014/0015 extra in the source).
  `EXPECTED_MIGRATION_COUNT = 12` (line 42) and the DDL-count assertions are
  also stale.
- **Why it matters:** the dev deploy applies migrations from the **bundle**, so
  the deployed `hub_system.kind` CHECK keeps the old enum; the
  `agreement-system` registry entry (seeded by
  `scripts/register-agreement-simulator.py`, `kind: agreement`) would be
  rejected by the DSQL CHECK at registration time — every agreement-path order
  fails `503 AgreementSystemUnavailable` from day one. The test stage missed it
  because `npm test` (jest) does not run the Python lambda tests.
- **Fix:** copy the three SQL files into the bundle; bump
  `EXPECTED_MIGRATION_COUNT` to 15 and the DDL-statement count test; re-run
  `uv run pytest tests/` in the lambda package.
- **Owner:** devops-engineer (owns `infra/**`), with backend-developer as
  reviewer of the sync (source of truth is the service migrations).

### RC-IA-2 — blocker — migration 0019 uses invalid DSQL `ASYNC` placement

- **File:** `services/product-ordering/migrations/0019_validate_ck_product_order_intake_path.sql:4`
  (and the byte-identical mirror
  `infra/lambda/product-ordering-migrations/src/galaxy_product_ordering_migrations/sql/0019_validate_ck_product_order_intake_path.sql`)
- **Problem:** the statement is
  `ALTER TABLE product_order ASYNC VALIDATE CONSTRAINT ck_product_order_intake_path;`
  The DSQL-supported grammar (docs: *ALTER TABLE — Syntax support*) is
  `ALTER TABLE ASYNC [ IF EXISTS ] [ ONLY ] name [ * ] VALIDATE CONSTRAINT
  constraint_name` — `ASYNC` precedes the table name. The hub's own
  `0015_validate_hub_system_kind_check.sql` uses the correct form
  (`ALTER TABLE ASYNC hub_system VALIDATE CONSTRAINT …`), so the two changes
  disagree; only one can be right, and the docs settle it.
- **Why it matters:** against real DSQL the statement is a syntax error → the
  product-ordering migrations custom resource fails → the ProductOrdering stack
  deploy fails (and the schema is left half-migrated: 0013–0018 applied, 0019
  not). Local tests cannot catch it (the runner's fakes/local Postgres never
  execute the real DSQL grammar).
- **Fix:** rewrite as
  `ALTER TABLE ASYNC product_order VALIDATE CONSTRAINT ck_product_order_intake_path;`
  in the service migration, then re-sync the infra mirror (the parity test
  forces both). Add a syntax-shape assertion to the migration tests if cheap.
- **Owner:** backend-developer (services/** is the source of truth);
  devops-engineer re-syncs the mirror per RC-IA-1's parity discipline.

### RC-IA-3 — major — naive vs aware datetime comparison raises an uncaught TypeError (500 on intake)

- **File:** `services/product-ordering/src/product_ordering/routing.py:225-229`
  (`_compare`); identical copy at
  `services/product-ordering/src/product_ordering/validation.py:103-107`
- **Problem:** when both sides parse as datetimes but one is offset-aware and
  the other naive, `left_dt < right_dt` raises
  `TypeError: can't compare offset-naive and offset-aware datetimes`, which
  propagates out of `routing.evaluate` / `validation.validate_contracted_values`
  as an unhandled 500. Reproduced:
  `evaluate([rule{requestedCompletionDate lte "2027-06-30T00:00:00Z"}],
  {requestedCompletionDate: "2027-06-15T00:00:00"})` → TypeError. Both inputs
  are valid per the contracts' `date-time`; Pydantic accepts naive datetimes on
  the order too.
- **Why it matters:** it violates both modules' documented contract —
  routing.py: "A value that cannot be compared … makes the predicate **not
  match** — fail closed"; validation.py: "Incomparable / type-mismatched values
  are **violations** (fail closed — never a silent pass)". A crash is worse than
  either: on the sync entry it is a 500 that does **not** consume the
  idempotency key but breaks the TMF error shape; on the async entry it forces
  pointless redeliveries. The mixed-offset case is realistic (CPQ sends `Z`
  dates; a rule author may store an offset-less local date, and save-time
  validation accepts both).
- **Fix:** in `_compare` (and `_equals` if desired), treat an
  awareness-mismatched pair as incomparable (return `None` / `False`) — e.g.
  compare `tzinfo is not None` on both sides before ordering, or normalise
  naive values to UTC at parse time — plus unit tests for the mixed-awareness
  matrix in `test_routing.py` and `test_validation.py`.
- **Owner:** backend-developer.

### RC-IA-4 — minor — the migration runner does not wait for VALIDATE CONSTRAINT jobs (comment claims it does)

- **File:** `services/product-ordering/migrations/0019_validate_ck_product_order_intake_path.sql:3`
  (comment) vs
  `infra/lambda/product-ordering-migrations/src/galaxy_product_ordering_migrations/migrate.py:145-149`
  (`_is_async_index_ddl` matches only `create index async` / `create unique index async`)
- **Problem:** 0019's comment says "the validate job is waited on by the
  migration runner's async-index detection" — it is not. `ALTER TABLE ASYNC …
  VALIDATE CONSTRAINT` returns a `job_id` (docs) that the runner never waits
  on; the version is recorded as applied immediately.
- **Why it matters:** benign today (existing `intake_path` rows are NULL and
  pass the CHECK), but the claim is wrong, and a future validate job that fails
  would leave the constraint `NOT VALID` with the migration marked applied and
  no signal. Design › Data model repeats the same wrong claim.
- **Fix:** either extend the runner's async detection to
  `alter table async … validate constraint` and wait via `sys.wait_for_job`, or
  correct the comment (and the design note) to state the job is not waited on.
- **Owner:** devops-engineer (runner is shared infra); backend-developer for the
  design-comment correction.

### RC-IA-5 — minor — the comparison helpers are duplicated verbatim between routing.py and validation.py

- **File:** `services/product-ordering/src/product_ordering/routing.py:188-230`
  vs `services/product-ordering/src/product_ordering/validation.py:67-108`
- **Problem:** `_is_number`, `_as_datetime`, `_equals`, `_compare` are
  character-identical in both modules. The design positions `routing.py` as
  "one shared pure, dependency-free module … so the same library can be reused
  … without drift" — yet validation re-implements it, and RC-IA-3's defect now
  exists **twice** (a fix must remember both copies).
- **Why it matters:** drift risk in the exact code path that decides accept vs
  reject; two places to fix for RC-IA-3.
- **Fix:** have `validation.py` import the helpers from `routing.py` (or a
  shared `comparison.py` inside the same package — no new dependency, stays
  pure).
- **Owner:** backend-developer.

### RC-IA-6 — minor — the per-submission rule reads execute a discarded COUNT(*)

- **File:** `services/product-ordering/src/product_ordering/repository.py:864-878`
  (`list_active_routing_rules`) and `:980-994` (`list_active_contracted_value_rules`)
- **Problem:** both go through `_list_rules`, which always runs the count query
  first; the intake path discards the total. That is one extra DSQL round-trip
  per submission (two on the agreement path) on the hot path.
- **Why it matters:** small but free to remove; the design's performance note
  ("the rule read is a plain SELECT") implies a single query.
- **Fix:** give `_list_rules` (or the two active-rule functions) a no-count
  path, or select directly with the fixed literals.
- **Owner:** backend-developer.

### RC-IA-7 — nit — production `assert` statements

- **File:** `services/product-ordering/src/product_ordering/accept.py:258`
  (`assert fired is not None`); `simulators/cpq/src/cpq_simulator/router.py`
  (`_set_agreement_state`: `assert item is not None`)
- **Problem:** `assert` is stripped under `python -O`; a defensive invariant
  silently disappears. Both are genuinely unreachable-false today, and the
  codebase has precedent, so this is taste-level.
- **Owner:** backend-developer (no action required).

### Pinned follow-ups (agreed — ride, do not block)

- **TEST-AIR-1** (board m-1365, minor, owner backend-developer):
  `simulators/cpq/src/cpq_simulator/agreements.py:85-91` —
  `agreement_resource` emits `null` for absent optional fields
  (`name`/`description`/`agreementType`/`agreementPeriod`/`engagedParty`/
  `agreementItem`), tripping ST108. Confirmed real; the ST108 exclusion is
  scoped to the two agreement-control ops and pinned by
  `…_null_optional_fields_defect_pinned`. No functional impact (the platform's
  Pydantic boundary tolerates the nulls; `Agreement` requires only the five
  verified fields).
- **TEST-AIR-2** (board m-1366, minor, owner backend-developer/technical-designer):
  `services/product-ordering/src/product_ordering/intake_rules.py:447,595` —
  `request.json.get("@type") not in (None, …)` accepts an explicit
  `"@type": null`. Confirmed real; a platform-wide pattern (the same idiom
  predates this change), scoped ST201 exclusion + deterministic pin in place.
  Fix belongs to a platform-wide hygiene pass, not this change.

---

## What was done well

- **ADR-0018 implemented exactly**: substitution before the SSRF guard,
  `quote(safe="")`, missing/empty/non-scalar → non-retryable
  `missing-path-param` with no request sent, orphan/missing `pathParams`
  rejected at save time naming the operation, `InvokeRequest` wire shape
  untouched, backward compatibility preserved.
- **D14 correction landed cleanly** (`8d62aadd`): the reference is the trigger;
  `intake_path` is `agreement` iff a reference is carried; the mis-routed
  rejection only fires for reference-less orders; a dedicated test pins the
  corrected behaviour.
- **D11's asymmetry is implemented, not just documented**: routing rejections
  return a 400 (persisted + replayed by `@idempotent`), agreement/validation
  failures raise (key not consumed → the 503-retry-creates-one-order scenario
  holds); the async entry logs + acks routing rejections and metrics them.
- **Error hygiene**: the agreement client never echoes the target's body or
  internal exception detail into TMF messages; malformed payloads fail closed
  to 503; the id-only read (href never fetched) is structural, not incidental.
- **DSQL discipline**: parameterized SQL with fixed condition literals,
  typed columns for everything filtered/sorted, opaque jsonb, async indexes,
  one DDL per file, `NOT VALID` + async validate pattern (modulo RC-IA-2).
- **Test quality**: behaviour-asserting, scenario-mapped (48/48 in the matrix),
  mutation-checked purity test for the routing library, scoped + pinned
  Schemathesis exclusions, independent-auth (D15) tests with no fall-through.
- **The infra deviation (m-1333 arbitration)** is delivered as arbitrated and
  honestly recorded in the design; the seed handler's sync-read flag fails
  closed against mis-wiring in both directions.

---

## Verification performed

- `git diff --stat cded622f..HEAD`; read all new/changed src in the three
  services + simulator + registration script + the infra diffs.
- Ran: product-ordering 481 ✅, integration-hub 310 ✅, cpq-simulator 236 ✅,
  the three changed security modules 125 ✅, infra `npm test` 468 ✅,
  ruff + `mypy --strict` on all three changed src packages ✅.
- Ran: `infra/lambda/integration-hub-migrations` pytest → **parity test FAILS**
  (RC-IA-1, reproduced).
- Reproduced RC-IA-3's TypeError against real code.
- Checked the DSQL `ALTER TABLE` grammar against the AWS user guide (RC-IA-2).

## Board

- Findings posted as one challenge per finding, addressed to the owner
  (RC-IA-1/RC-IA-4 → devops-engineer; RC-IA-2/3/5/6 → backend-developer),
  refs `file:line`.
- m-1371 (test stage PASS, addressed to me) answered in-thread: test-stage
  artifacts reviewed, exclusions verified as scoped + pinned, the two pinned
  defects confirmed and routed as follow-ups; the blockers above are new
  findings outside the test stage's scope (deploy bundle + DSQL grammar +
  comparison edge case), which the test stage could not have caught.

```handoff
status: CHANGES_REQUESTED
change: add-intake-routing-and-agreement
stage: review-code
agent: code-reviewer
summary: The implementation is faithful to the specs, design (incl. corrected D14 and ADR-0018/0019) and the 1.1.0 contracts, with clean DSQL/parameterized SQL, TMF630 conventions and strong scenario-mapped tests. Three defects block: the hub's kind-CHECK migrations were never synced into the deploy lambda bundle (parity test fails; the agreement-system entry would be rejected at deploy), product-ordering migration 0019 uses invalid DSQL ASYNC placement (deploy-time syntax error), and naive-vs-aware datetime comparison raises an uncaught TypeError turning documented fail-closed paths into 500s. The two pinned minor test-stage defects (TEST-AIR-1/2) are confirmed and ride as follow-ups.
artifacts:
  - openspec/changes/add-intake-routing-and-agreement/factory/review-code.md
issues:
  - id: review-code-1
    severity: blocker
    owner: devops-engineer
    detail: RC-IA-1 — services/integration-hub/migrations/0013-0015 not synced into infra/lambda/integration-hub-migrations/src/galaxy_integration_hub_migrations/sql/; the bundle parity test fails (verified) and the deployed hub_system.kind CHECK stays narrow, so the agreement-system registry entry fails at deploy. Sync the three files, bump EXPECTED_MIGRATION_COUNT 12→15 (+ the DDL-count test), re-run the lambda's pytest.
  - id: review-code-2
    severity: blocker
    owner: backend-developer
    detail: RC-IA-2 — services/product-ordering/migrations/0019:4 uses "ALTER TABLE product_order ASYNC VALIDATE CONSTRAINT …"; DSQL's only supported form is "ALTER TABLE ASYNC <name> VALIDATE CONSTRAINT …" (hub 0015 is correct). Syntax error at deploy → ProductOrdering migrations CR fails. Fix the service file and re-sync the byte-identical infra mirror.
  - id: review-code-3
    severity: major
    owner: backend-developer
    detail: RC-IA-3 — routing.py:225-229 and validation.py:103-107 (_compare): an offset-aware vs offset-naive datetime pair raises an uncaught TypeError → 500 on the intake path, violating both modules' documented fail-closed semantics (reproduced; both inputs valid per contract date-time). Treat awareness-mismatched pairs as incomparable and add matrix tests.
  - id: review-code-4
    severity: minor
    owner: devops-engineer
    detail: RC-IA-4 — the migration runner's _is_async_index_ddl does not match ALTER TABLE ASYNC … VALIDATE CONSTRAINT, so its job_id is never waited on, contradicting migration 0019's comment (and the design note). Extend the detection or correct the claim.
  - id: review-code-5
    severity: minor
    owner: backend-developer
    detail: RC-IA-5 — _is_number/_as_datetime/_equals/_compare duplicated verbatim between routing.py and validation.py; share one implementation (RC-IA-3's fix must land in both copies today).
  - id: review-code-6
    severity: minor
    owner: backend-developer
    detail: RC-IA-6 — list_active_routing_rules / list_active_contracted_value_rules run a discarded COUNT(*) per submission (repository.py:864-878, 980-994); add a no-count path.
questions:
next: factory
```