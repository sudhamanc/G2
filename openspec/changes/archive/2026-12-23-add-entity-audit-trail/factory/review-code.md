# Code review: add-entity-audit-trail

Verdict: **PASS** (re-review; all prior findings verified fixed)
Reviewer: code-reviewer · 2026-12-17 · re-review at git 3cb25710 (main)
First review: 2026-12-17 at git 08ddf33a — CHANGES_REQUESTED (1 major, 1 minor, 4 nits).
Scope: groups 4–6 (the shared `galaxy_common.audit` library + the orchestration,
project-management and product-ordering audit tables, write hooks and read
surfaces), plus the RC-AUD-1/2 + nit fix commits (dbf58dd3 design ruling,
3cb25710 code fix). **Group 7 (additive infra — the `viewProductOrderData`
Cedar registration, IAM, config) is held behind the migration-CR fix and NOT
yet built; it is noted as pending below and covered by a follow-up review —
it does not affect this verdict.**

Inputs: proposal.md, specs/** (36 scenarios), design.md (incl. the m-2088
ruling, the m-2139 RC-AUD-1 ruling and the corrected D4/Workflows-6/
DynamoDB-note/hook-table rationale), tasks.md, factory/test-report.md (PASS),
factory/threat-model.md; the build commits 3f605e11 → 08ddf33a and the fix
commits dbf58dd3 + 3cb25710.

---

## Re-review summary (2026-12-17)

Every prior finding was verified fixed against the delivered code — not just
claimed on the board. The RC-AUD-1 fix follows the m-2139 ruling exactly
(conditional-INSERT fold on the reject entry's natural key; the once-only
guarantee PRESERVED, no spec scoping), the RC-AUD-2 fix is the trivial skip,
and all four nits are delivered. The regression pins are genuine and
sensitive: `test_replayed_rejection_folds_into_one_entry` reproduces the
original 2-row probe (it would fail on the pre-fix code), and the test fake's
`_insert_if_absent` faithfully applies the `NOT EXISTS` predicate over the
fold table rather than papering over the shape.

**Gates re-run during this re-review (all green):**
`services/product-ordering tests/test_audit.py` 22 passed + full suite 618
passed; `packages/py-common tests/test_audit.py` 34 passed;
`services/orchestration tests/test_audit.py` 29 passed;
`services/project-management tests/test_audit.py` 18 passed;
`tests/contract/test_entity_audit_trail_contract.py` +
`tests/integration/test_entity_audit_trail_local.py` +
`tests/security/test_entity_audit_trail_security.py` 40 passed; ruff clean on
all four touched packages; `npx openspec validate add-entity-audit-trail
--strict` valid.

---

## Findings — resolution status

### RC-AUD-1 — major — replayed sync intake rejection wrote a SECOND `reject` entry — **RESOLVED**

- **Board:** m-2132 (verified + closed; ruling m-2139; fix answer m-2143; re-review answer m-2151).
- **Fix (git 3cb25710, per the m-2139 ruling — option (a), conditional-INSERT
  dedup, once-only guarantee preserved, no spec scoping):**
  - `packages/py-common/src/galaxy_common/audit.py` — additive
    `AuditWriter.write_if_absent(conn, entry, fold_sql, fold_params)`: the
    shared row pipeline is extracted into `_guarded_row` so the conditional
    variant runs the **same** vocabulary validation → redact →
    `assert_no_secrets` → parameterized INSERT ordering (the guard runs over
    the full row before the INSERT — verified by the new unit tests: a
    secret-shaped value aborts before any SQL; no value is interpolated into
    the SQL text; 14 params in order), then issues
    `INSERT … SELECT %s… WHERE NOT EXISTS (fold_sql)` in one statement.
  - `services/product-ordering/src/product_ordering/audit.py` — new
    `write_reject(...)` folds on `(entity_id, action='reject',
    context->>'reasonCode')` via the existing 0025 index prefix; the
    `reasonCode` jsonb extraction runs over that entity's rows only (no new
    index, no new table); `correlation_id` deliberately excluded from the
    fold key; **no** unique constraint added (D4 honored).
  - `services/product-ordering/src/product_ordering/accept.py` —
    `_record_intake_rejection` calls `audit.write_reject` inside the existing
    short `db.transaction`, so BOTH call sites (the `_accept` exception path
    and the routing-rejection return path) share the fold; the false
    "sync replays are answered from the idempotency store without re-entering
    (one entry, forever)" claim is replaced everywhere (docstrings + the
    routing-path comment) with the fold semantics.
  - Concurrency: DSQL serializable isolation + the existing OCC retry
    (40001/OC000) — two concurrent replays conflict, one retries, sees the
    committed row and folds.
- **Design corrected (git dbf58dd3, per m-2139):** D4 rewritten (the
  exception path is the one gap the two layers do not cover; the fold is a
  surgical correction of D4's falsified premise, not the rejected third
  layer), the flow-1 note, the DynamoDB note, Workflows 6 item 6 and the
  hook-table row all carry the corrected rationale — **and match the code
  exactly** (fold key, correlation_id exclusion, no unique constraint, both
  call sites, accepted fold cost).
- **Regression pins (genuine and sensitive):**
  `test_replayed_rejection_folds_into_one_entry` — two `create_handler` calls
  with the same Idempotency-Key on a catalog-rejected body (my original
  probe) → both 400, exactly ONE reject row; fails on the pre-fix code (2
  rows). `test_different_reason_rejection_is_still_recorded` — the fold is
  reason-scoped, not entity-scoped: a different-`reasonCode` rejection for
  the same entity IS recorded ("every rejection with its reason" honored).
  The test fake learned the conditional-INSERT shape and `col->>'key'`
  extraction faithfully (the `NOT EXISTS` predicate is applied over the fold
  table's rows with the statement's trailing params).
- **Verdict: genuinely resolved — not papered over.**

### RC-AUD-2 — minor — empty merge-patch wrote an `update` entry with empty old/new maps — **RESOLVED**

- **Board:** m-2133 (verified + closed; fix answer m-2144; re-review answer m-2152).
- **Fix (git 3cb25710):** `orders.update_product_order` skips the `audit.write`
  when `old_map` and `new_map` are both empty; a patch setting a field to its
  current value still records old==new (kept, per the review). Pinned by
  `test_empty_merge_patch_writes_no_update_entry` (create → PATCH `{}` → 200,
  zero update rows; fails on the pre-fix code).
- **Verdict: resolved.**

### RC-AUD-3 — nit — stale "Board note raised for confirmation" comment — **RESOLVED**

- **Board:** m-2134 (re-review answer m-2153).
- **Fix:** the comment in `orchestration/reads.py` `_AUDIT_VIEW_RESOURCE` now
  states the actual rationale (the read rides the permit-covered `ProcessFlow`
  resource — the same one `list_process_flow` is gated on; design › Handlers).
  No board note was posted — correct: the choice was already right and the
  review itself confirmed it.

### RC-AUD-4 — nit — entry `href` points at an unrouted `/auditRecord/{id}` — **RESOLVED (documentation option; assessment below)**

- **Board:** m-2134.
- **Fix:** all three `audit_to_resource` mappers (product-ordering `orders.py`,
  orchestration `reads.py`, project-management `reads.py`) document that
  `href` is the entry's canonical resource path, that the contract deliberately
  declares no retrieve operation (collection-only; the subpath 404s), and that
  pointing `href` at the collection URI instead is a contract-side decision.
- **Assessment of the contract-side option (per the re-review dispatch):**
  the delivered mapper documentation is **sufficient**. The contract examples
  pin the current shape (verified: `contracts/openapi/product-ordering.yaml`
  examples carry `/auditRecord/{id}` hrefs), so a mapper-only repoint would be
  contract drift (§8.1) — the developer was right to leave it. Repointing at
  the collection URI or adding a retrieve operation is a contract change that
  would need its own change cycle and buys nothing at showcase scope. **No
  contract follow-up required**; recorded as an optional future-cycle nicety.

### RC-AUD-5 — nit — `revise` context `changes` listed every revision item — **RESOLVED**

- **Board:** m-2134.
- **Fix:** the `revise` entry's `context.changes` now lists ONLY items that
  actually changed (non-empty diff) or were added (no matching original
  `item_key`); the per-item diffs are computed once in the transaction and
  shared with the per-item `update` entries. Existing pins hold
  (`test_revision_records_what_changed`; an unchanged-only revision now
  carries `changes: []` — honest).

### RC-AUD-6 — nit — PM collection row-filter capped at 10000 per table — **RESOLVED**

- **Board:** m-2134.
- **Fix:** the cap is a named constant (`_AUDIT_ROW_FILTER_CAP`) and hitting
  it logs a warning per table naming the entity type, so the fail-closed
  truncation is observable.

---

## Pending (not a finding — follow-up review covers it)

- **Group 7 infra (additive):** the `viewProductOrderData` Cedar action
  registration + role permits (`infra/lib/identity-stack.ts`), the
  `GALAXY_ASYNC_INTAKE_SYSTEM_ID` consumer env entry, and any IAM/config
  deltas are held behind the migration-CR fix and NOT yet built. Until they
  land, the product-ordering audit read fails closed (no permit → 403/503) —
  the intended posture. The follow-up review covers group 7.
- **Agent-track MCP tools** (`get_audit_history` on project-status /
  orchestration-fallout): deferred to the agent track per plan decision
  m-1721 — recorded, not missing.
- **Deploy-gated legs:** the task 8.3 dev-cluster legs and the task 10.2 smoke
  (per test-report §9).

## What was done well (first review, still true; re-review additions)

- **The shared library is exactly right:** frozen record shape, constructor-
  validated table name, vocabulary validation before any SQL, redact →
  secret-guard → parameterized INSERT ordering, injectable classifier,
  `resolve_actor` that can never be anonymous. Every component module is a
  thin, identical wrapper.
- **The write hooks are faithful to the m-2087 pattern:** every audit write
  rides an existing DSQL transaction; the durable-execution hooks add no
  steps, callbacks, waits or saga changes.
- **The amendment classification is complete and honest:** all five
  `revision*` classifications in one OCC transaction, `revisionUntouched`
  without fabricated changes, and the `oldValuesRecorded: false` no-back-fill
  case handled.
- **The m-2088 ruling is implemented exactly** — typed fields +
  characteristics by name, the shadowing rule, empty diff → no entry.
- **The read surfaces are disciplined:** the pinned validation order on all
  three components, fail-closed gates, zero-entry disclosure on deny paths,
  `fields=` as a post-query projection, and the router-side TMF-shaped 405.
- **Migrations obey every DSQL rule checked:** ASYNC indexes, text+CHECK
  enums, typed filter columns, parameterized SQL, correct per-component
  numbering.
- **Re-review additions:** the RC-AUD-1 fix is a model correction — the
  ruling (m-2139) is precise, the design rationale was corrected in ALL five
  places it appeared and matches the code, the py-common addition is strictly
  additive (one method + a private extraction of the existing pipeline), and
  the regression pins close the exact gap that let the defect through (the
  original scenario replayed the SUCCESS path only).

## Verification notes (re-review)

- Read the full fix diff (3cb25710) and the design correction (dbf58dd3);
  checked each m-2139 ruling item against the code.
- Ran: product-ordering `test_audit.py` 22 + full suite 618; py-common
  `test_audit.py` 34; orchestration `test_audit.py` 29; PM `test_audit.py` 18;
  contract + integration + security 40 — all green. Ruff clean on py-common,
  product-ordering, project-management, orchestration. `openspec validate
  --strict` valid.
- Board: replied to the re-review request m-2147 (m-2150); verified and
  CLOSED m-2132 (RC-AUD-1) and m-2133 (RC-AUD-2) as raiser; answered m-2134
  (nits, incl. the RC-AUD-4 contract-side assessment). m-2110/m-2126 were
  answered in the first review (test-engineer closes those).

---

```handoff
status: PASS
change: add-entity-audit-trail
stage: review-code
agent: code-reviewer
summary: Re-review PASS — all six prior findings verified fixed against the delivered code, not just claimed. RC-AUD-1 (major): the reject entry is now a conditional INSERT folded on (entity_id, action='reject', context->>'reasonCode') via an additive AuditWriter.write_if_absent that preserves the redact→assert_no_secrets→parameterized-INSERT ordering; correlation_id excluded from the fold key; both call sites share the fold; the design rationale is corrected in all five places and matches the code per the m-2139 ruling; the regression pins are genuine and sensitive (they reproduce my original 2-row probe). RC-AUD-2 (minor): empty merge-patch writes no entry, pinned. All four nits delivered; RC-AUD-4's mapper documentation is sufficient — no contract follow-up needed. Gates re-run green: 761 scoped tests, ruff clean on all four touched packages, openspec validate --strict valid. Group 7 infra remains pending behind the migration-CR fix (follow-up review).
artifacts:
  - openspec/changes/add-entity-audit-trail/factory/review-code.md
issues: []
questions:
next: factory
```