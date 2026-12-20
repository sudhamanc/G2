# Code review: add-catalog-effective-dates-and-promotion

**Verdict: PASS** (3 minors + 1 nit, all non-blocking follow-ups; no blockers, no majors)

- Stage: review-code (code half of the review gate; security half runs in parallel)
- Agent: code-reviewer
- Date: 2026-12-20
- Reviewed against: `design.md` (HLD D1–D10 + LLD), AGENTS.md §8, the four bumped
  contracts, `factory/test-report.md` (PASS, 82/82, coverage 93/95%), and the
  files-changed list from the handoff.
- Commits reviewed: backend build `e040c759`; group-9 infra `d966ffb2` + `0ff4699d`
  (leaning on the prior early-infra PASS, m-2299/m-2307, re-verified below);
  TEST-CAT fixes `c6e54be0` / `b3992656` / `cac86039`; m-2423 env-context fix
  `8c49ca53`; RC-9-1 doc fix `c15d8853`.
- Scope: `services/product-catalog/src`, `services/service-catalog/src`,
  `packages/py-common/src/galaxy_common/{audit,policy}.py`, both `migrations/`
  sets, `infra/lib/{product,service}-catalog-stack.ts`, the promotion/audit
  contract surfaces, and the group-10 + fix test pins.

## Summary

The delivered build is a faithful, high-quality implementation of the design. All
six behaviours in the handoff scope are present and correct: the effective-dates
model (typed `valid_from`/`valid_to`, activation gate, expiry sweep), environments
(dev-only authoring via a fail-closed `has`-guarded Cedar forbid; `test`/`prod`
written exclusively by promotion), the `promotionRequest` family (state machine,
Cedar approval separation, atomic apply, one-step most-recent-only rollback with a
recorded rollback point), the read-only `auditRecord` collection (structural 405,
auth-only reads), the five TEST-CAT fixes, and the m-2423 environment-context
pre-read. The threat-model fixes TM-01…TM-05 are all wired. DSQL discipline is
clean (typed columns for every filtered field, `text`+`CHECK` enums,
`CREATE INDEX ASYNC`, parameterized SQL only, family-guard write-skew serializer,
copy-swap rule-head re-key, same-transaction audit + outbox). No blockers or
majors were found; the four findings below are all minors/nits and are listed for
follow-up.

## Findings

### RC-CAT-1 — minor — first rule-promotion rollback leaves a stale rule-head pointer

- **file:line** `services/service-catalog/src/service_catalog/promotions.py:1487-1491`
- **Problem** In the rollback transaction, the rule-head is pointed back at the
  rollback point only when `rollback_point_id is not None`:
  ```python
  if source_type == "decompositionRule" and rollback_point_id is not None:
      repository.set_rule_head(conn, family_key, target_environment, str(rollback_point_id))
  ```
  For a **first** promotion into the target environment (`rollback_point_id is
  None`), the applied rule is retired but the head is left pointing at that now-
  retired rule — an inconsistent guard row. The apply path always upserts the head
  (`_apply_rule_promotion`, line 1077), so the None branch is the only one that
  leaves the head dangling.
- **Why it matters** Low impact, but it is a genuine asymmetry (the restoration
  branch exists, the clear branch does not) and it leaves a guard row pointing at a
  retired rule. **Confirmed functionally harmless today:** decomposition/evaluate
  resolution (`_ACTIVE_RULE_FOR`) and promotion predecessor lookup
  (`find_active_rule_in_environment`) read the **rule table**, not the head; the
  only head-value reader, G1 `activate_rule` (repository.py:1206-1227), tolerates a
  stale head via the `predecessor = None` fallback and self-heals on the next
  activation; and a retired rule can never reach `activate_rule` (retired is
  terminal for clients). So the "one active rule per (product_spec_id,
  environment)" invariant is never violated.
- **Suggested fix** On a rule rollback, always set the head: to the rollback point
  when present, otherwise clear it (mirror `retire_rule`'s `_SET_HEAD(None, …)`,
  repository.py:1238). A one-line addition in the `rollback_point_id is None`
  branch.
- **Owner** backend-developer. Non-blocking (nit-grade impact, minor-grade
  cleanliness); fix at the next service-catalog touch or fold into a follow-up.

### RC-CAT-2 — minor — migration VALIDATE-job comments overstate the runner

- **file:line** `services/product-catalog/migrations/0014_product_spec_environment_validate.sql:1-2`
  (and `0018_product_spec_valid_window_validate.sql`; service-catalog counterparts
  `0028`/`0032`/`0040`)
- **Problem** The migration comments assert "the migration runner waits for VALIDATE
  jobs, design › Data model › Migration-runner note." The design's note
  (design.md:980-984) says the opposite: "The delivered runner waits for async
  **index** jobs; the build must confirm it also waits for VALIDATE jobs (or poll
  `sys.jobs`)." And the runner does not: `galaxy_common.db._is_async_index_ddl`
  (db.py:517-521) matches only `create index async` / `create unique index async`,
  so `ALTER TABLE ASYNC … VALIDATE CONSTRAINT` jobs are **not** awaited (recorded
  in test-report.md › Migration-runner behaviour). The comment misquotes the design
  and claims behaviour the code does not have.
- **Why it matters** Comment-only, and **no functional break today** — the
  constraint-swap migrations (0019→0020, 0041→0042) depend on
  `CREATE UNIQUE INDEX ASYNC`, which the runner **does** wait for, and the VALIDATE
  files validate CHECK constraints that no later migration depends on. But a
  misleading comment in shipped code can cause a future maintainer to add a
  migration that depends on a validated constraint, trusting the comment.
- **Suggested fix** The durable fix is task 1.2 (devops, already queued): make the
  runner await VALIDATE jobs (or poll `sys.jobs`), which makes the comments true.
  Until 1.2 lands, soften the comments to match the delivered runner. Either way the
  comment and the runner must agree.
- **Owner** devops-engineer (task 1.2); backend-developer may soften the comments
  now if 1.2 slips. Non-blocking — 1.2 is already tracked.

### RC-CAT-3 — minor — test report says py-common was unchanged; it was

- **file:line** `openspec/changes/add-catalog-effective-dates-and-promotion/factory/test-report.md:140-141`
- **Problem** The coverage note states "(py-common was not changed by this change —
  the shared `AuditWriter` is reused, design D8.)" But backend build `e040c759`
  **does** change py-common: `galaxy_common/audit.py` (+145 — the catalog column
  shape, `CATALOG_ACTIONS`/`CATALOG_ENVIRONMENTS` vocabularies, `environment`
  field) and `galaxy_common/policy.py` (+23 — the `require_environment`
  TM-01 defense-in-depth). Per AGENTS.md §8.7 the 80% line-coverage gate applies to
  **changed packages**, and the report's coverage table omits py-common.
- **Why it matters** Report accuracy only — I re-ran the py-common suite to check:
  **429 passed, 94% line coverage** (`audit.py` 98%, `policy.py` 88%), comfortably
  above the 80% gate. So there is **no coverage gap**; the note is simply
  inaccurate. Backward compatibility is preserved (order components construct
  `AuditWriter` without `environments` → the delivered order shape; the catalog
  shape is opt-in).
- **Suggested fix** Correct the note to record that py-common was changed
  (additively) and report its coverage (94%). No code change.
- **Owner** test-engineer. Non-blocking.

### RC-CAT-4 — nit — TMF paging/fields helpers duplicated across modules

- **file:line** `services/product-catalog/src/product_catalog/promotions.py:597-643`
  and `audit.py:170-246`; `services/service-catalog/src/service_catalog/promotions.py:634`
- **Problem** The TMF630 paging/selection helpers (`_parse_paging`, `_parse_fields`,
  `_apply_fields`, `_page_headers`, `_path_id`, `_uuid_or_404`) are near-identically
  duplicated in product-catalog `promotions.py` and `audit.py`, and in
  service-catalog `promotions.py` (which also has `web.parse_paging`). ~60 lines
  repeated per module.
- **Why it matters** Maintainability only — the duplication is small, self-contained
  and consistent, so there is no behavioural risk. Consolidating would reduce the
  surface for drift (e.g. the limit cap or the `fields=` allow-list logic changing
  in one copy but not the other).
- **Suggested fix** Optional cleanup: factor the helpers into a shared module
  (service-catalog already has `web.py`; product-catalog has no `web.py` — one could
  be added, or the helpers lifted into the existing `domain`/`common` module).
- **Owner** backend-developer. Non-blocking, optional.

## What was done well

- **Faithful to the design.** D1–D10 are implemented as written: the `has`-guarded
  fail-closed Cedar forbid (design › Security and IAM policy 1, byte-matched in
  `product-catalog-stack.ts:208-209`), per-`(family, environment)` versioning, the
  atomic single-transaction promotion apply (Workflows B), one-step
  most-recent-only rollback with a recorded rollback point (Workflows C), and the
  read-only `auditRecord` collection with a structural router 405.
- **Threat-model fixes all wired.** TM-01 (`has`-guarded forbid **and** the
  `require_environment` 503 wrapper, policy.py:316-327), TM-02 (active-source pin at
  creation + approval re-check), TM-03 (0-rows-pinned rollback swap, no partial
  swap), TM-04 (`SourceExpired` at approval), TM-05 (sweep role scoped to exactly
  the expired-retirement writes — DSQL connect + M2M secret only, no VP/Cognito/
  DynamoDB grants, `product-catalog-stack.ts:497-536`).
- **DSQL discipline.** Typed columns for every filtered/sorted field, `text`+`CHECK`
  enums (no `CREATE TYPE`), `CREATE INDEX ASYNC`, parameterized SQL only, the
  family-guard row as the write-skew serializer (D9), the rule-head re-key as a
  copy-swap (0044-0047), and audit + outbox rows written in the same transaction as
  the state change (structural "rejected operations write nothing").
- **Clean, correct TEST-CAT fixes.** `exclude_none` promotion responses (contract
  declares optional attributes non-nullable `type: string`, so omission is the
  right fix), per-field `minLength: 1` on serviceLink refs, explicit `retired`
  status on the predecessor event, environment context on create authorize, and the
  environment collection filters — each matches the contract and the repo TMF
  conventions.
- **m-2423 pre-read mirrors product-catalog.** The SC patch/delete/link paths
  pre-read the stored version's environment (unknown id → `"dev"`, authorize passes,
  load 404s) and pattern mutations carry the `"dev"` constant per the m-2433
  decision — the validation order (pre-read → `fields=` → authorize → load) matches
  the design, and the 10 preread pins drive the real router (behaviour, not
  implementation).
- **Good test hygiene.** Behavior-driven pins through the real router with faked
  DSQL/policy/publisher; the concurrency fake exercises the real repository + OCC
  retry wrapper; coverage 93/95% (py-common 94%); no TODOs, no `print`, no
  hard-coded secrets in the changed sources.

## Re-review note

This is the formal code-review gate. The prior early-infra review (m-2299, group-9
infra) PASSed; this review re-verified the Cedar text, the sweep-role grants and
the RC-9-1 doc fix (`c15d8853` — design Workflows A/B/C now correctly omit
`row_version` from the product-catalog statements, matching the shipped code). The
four findings above are new and are all non-blocking.

## Board record

Threads addressed to code-reviewer for this change, all answered: m-2414
(test-engineer review-request → reply m-2451), m-2299 (devops group-9 infra
review-request, early PASS m-2305 → RC-9-1 verification reply m-2452), m-2185
(frontend api-clients regeneration → PASSed earlier at m-2313/m-2314). Findings
posted one-per-finding: RC-CAT-1 (m-2453, backend-developer), RC-CAT-2 (m-2454,
devops-engineer), RC-CAT-3 (m-2455, test-engineer), RC-CAT-4 (m-2456,
backend-developer). All four are non-blocking follow-ups; none gates the PASS.

(Note: `threads --open --to code-reviewer` also lists ~92 stale review-request
threads from prior changes that already passed review — answered but left open by
their raisers. That is board-hygiene debt for the factory to sweep, outside this
handoff's scope.)