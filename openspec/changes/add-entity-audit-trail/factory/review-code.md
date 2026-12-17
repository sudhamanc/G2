# Code review: add-entity-audit-trail

Verdict: **CHANGES_REQUESTED** (1 major, 1 minor, 4 nits)
Reviewer: code-reviewer · 2026-12-17 · git 08ddf33a (main)
Scope: groups 4–6 (the shared `galaxy_common.audit` library + the orchestration,
project-management and product-ordering audit tables, write hooks and read
surfaces), plus the test-stage artifacts handed over on m-2110/m-2126.
**Group 7 (additive infra — the `viewProductOrderData` Cedar registration, IAM,
config) is held behind the migration-CR fix and NOT yet built; it is noted as
pending below and covered by a follow-up review — it does not affect this
verdict.**

Inputs: proposal.md, specs/** (36 scenarios), design.md (incl. the m-2088
ruling + the Workflows 6 hook table), tasks.md, factory/test-report.md (PASS),
factory/threat-model.md; the build commits 3f605e11 → 08ddf33a.

---

## Summary

The build is a high-quality, faithful implementation of the design. The shared
library is correct and genuinely reusable; the write hooks ride the existing
transactions exactly as the m-2087/m-2093 pattern requires (no new durable
steps, no execution-shape change); the read surfaces implement the four-level
audit model, the pinned validation order, paging and the 403/404 posture; the
m-2088 ruling is implemented exactly (typed fields + `requestedCompletionDate`
characteristic by name, empty diff → no entry, entry keyed on `item_key` with
the ORIGINAL order's uuid + `context{revisionOrderId}`); the migrations obey
every DSQL rule checked (ASYNC indexes, text+CHECK enums, parameterized SQL,
correct per-component numbering); and the test-stage artifacts are well-built
(verified by running the scoped suites: py-common audit 32, orchestration
audit+wait-timeout 30, PM audit 18, product-ordering audit 19, contract+
integration+security 40 — all green; ruff clean; `openspec validate --strict`
valid).

The one major finding is a **spec violation the test stage structurally could
not catch**: the once-only guarantee does not hold for the sync **rejection**
path, because the reject entry is written on the exception path that the
delivered idempotency layer (correctly, per ICA-03) does not protect. It was
found by code reading and **empirically confirmed** with a probe over the
delivered test fakes.

---

## Findings

### RC-AUD-1 — major — replayed sync intake rejection writes a SECOND `reject` entry

- **File:** `services/product-ordering/src/product_ordering/accept.py`
  (`_accept` / `_record_intake_rejection`); design rationale in
  `openspec/changes/add-entity-audit-trail/design.md` › Workflows 6;
  interaction with `packages/py-common/src/galaxy_common/handler.py` (ICA-03).
- **Board:** m-2132 (red-flag, owner backend-developer + technical-designer).
- **Problem:** the product-ordering spec requirement "Audit entries cover sync
  and async intake once and only once" says a duplicate submission — replayed
  with the same idempotency key — "MUST return the original result and MUST
  NOT produce a second audit entry". A replayed **rejected** submission on the
  sync entry (same `Idempotency-Key`, same rejected payload) produces a second
  `reject` entry. **Empirically verified** during this review (probe over the
  delivered test fakes: two `create_handler` calls with the same key on a
  catalog-rejected body → 2 reject rows).
- **Root cause:** the design's stated rationale — "sync replays are answered
  from the idempotency store without re-entering (one entry, forever)" — does
  not hold on the exception path. The delivered idempotency layer deliberately
  DELETES the IN_PROGRESS record on any raised exception (ICA-03: a 4xx/5xx
  must not poison the key, so a client can fix and resubmit), and the reject
  entry is written in `_accept`'s `except TmfApiError(VALIDATION)` path before
  the re-raise. No COMPLETE record is ever stored for a rejected submission,
  so every same-key replay re-enters `_accept_core`, is rejected again, and
  writes another entry. The realistic reachable case: a client that timed out
  waiting for the 400 retries with the same key.
  - The routing-rejected path is **safe** (it returns the 400, which IS stored
    and answered from the store).
  - The async path is **safe** (permanent failures are acked; no redelivery).
  - The pinned scenario passes because it replays the SUCCESS path only.
- **Why it matters:** this change's core promise is an exactly-once entity
  audit trail; the one entry written on a FAILURE path is the one entry the
  idempotency layer cannot protect. A MUST-level spec requirement is violated
  on a reachable path.
- **Suggested fix (needs a design decision — D4 ruled out new dedup
  machinery):**
  - (a) code fix: make `_record_intake_rejection` idempotent on the natural
    key — a conditional INSERT (`WHERE NOT EXISTS` a reject row for the same
    `entity_id` + `reasonCode` in the same short transaction), accepting that a
    genuine later re-rejection of the same order with the same reason folds
    into the first entry; or
  - (b) design/spec ruling: under the delivered ICA-03 semantics a same-key
    resubmission after a 400 IS a new submission (the key is not consumed), so
    scope the requirement's once-only guarantee to accepted (stored)
    submissions and record the correspondence (spec-delta amendment).
- **Owner:** backend-developer (code) / technical-designer (ruling); factory
  arbitrates which path.

### RC-AUD-2 — minor — empty merge-patch writes an `update` entry with empty old/new maps

- **File:** `services/product-ordering/src/product_ordering/orders.py`
  (`update_product_order`, the `audit.write` after `update_order_content`).
- **Board:** m-2133 (red-flag, owner backend-developer).
- **Problem:** the `update` audit entry is written unconditionally. A PATCH
  with body `{}` (accepted by the closed model — all fields optional, so
  `present = body.model_fields_set` is empty) commits a no-op content update
  and writes one `update` entry with empty old/new maps. **Empirically
  verified** (probe: create → PATCH `{}` → 200 + one update row with
  `old={} new={}`).
- **Why it matters:** a fabricated no-change entry — the same change applies
  the opposite rule everywhere else (empty revision diff → NO entry per the
  m-2088 ruling; `revisionUntouched` carries no fabricated field changes). It
  erodes the entry shape's "changed fields with old and new values" contract.
- **Suggested fix:** skip the `audit.write` when `old_map` and `new_map` are
  both empty. (A patch setting a field to its current value still records
  old==new — a real change request, fine to keep.)
- **Owner:** backend-developer.

### RC-AUD-3 — nit — stale "Board note raised for confirmation" comment

- **File:** `services/orchestration/src/orchestration/reads.py`
  (`_AUDIT_VIEW_RESOURCE`).
- **Board:** m-2134 (message, follow-up).
- **Problem:** the comment claims a board note was raised for confirmation of
  the `ProcessFlow` resource choice; no such thread exists (searched — open
  and closed). The choice itself is correct (`viewOrchestrationData` on the
  permit-covered `ProcessFlow` resource — exactly the delivered
  `list_process_flow` posture, design › Handlers).
- **Fix:** correct the comment or post the note. **Owner:** backend-developer.

### RC-AUD-4 — nit — entry `href` points at an unrouted `/auditRecord/{id}`

- **File:** all three `audit_to_resource` mappers + the three contract
  examples.
- **Board:** m-2134.
- **Problem:** TMF630 convention is that `href` resolves; the router serves
  the collection only (a GET on the subpath 404s). The contracts deliberately
  declare no retrieve operation and the examples pin this shape, so this is a
  conformance wart, not a defect.
- **Fix (optional):** point `href` at the collection URI or document the
  entry-point convention. **Owner:** backend-developer (contract-side:
  technical-designer).

### RC-AUD-5 — nit — `revise` context `changes` lists every revision item

- **File:** `services/product-ordering/src/product_ordering/accept.py`
  (the `revise` entry's `change_list`).
- **Board:** m-2134.
- **Problem:** the list carries every revision item with its TMF item action
  (all `"add"` — a TMF622 revision resubmits the full item list), including
  items the diff leaves unchanged; the key name `changes` over-promises. The
  real old/new diffs live in the per-item `update` entries (correct).
- **Fix (optional):** filter to changed/added items or rename the key (e.g.
  `items`). **Owner:** backend-developer.

### RC-AUD-6 — nit — PM collection row-filter caps at 10000 per table

- **File:** `services/project-management/src/project_management/repository.py`
  (`audit_entity_ids_under_projects`).
- **Board:** m-2134.
- **Problem:** beyond 10000 entities per table the collection read silently
  truncates — fail-closed (entries hidden, never leaked) and documented in the
  code; fine at showcase volumes.
- **Fix (optional):** log/metric when the cap is hit so truncation is
  observable. **Owner:** backend-developer.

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

## What was done well

- **The shared library is exactly right:** frozen record shape, constructor-
  validated table name (`fullmatch` — the trailing-newline trap pinned),
  vocabulary validation before any SQL, redact → secret-guard → parameterized
  INSERT ordering, injectable classifier for change #9, `resolve_actor` that
  can never be anonymous. Every component module is a thin, identical wrapper
  — no duplication of library functionality.
- **The write hooks are faithful to the m-2087 pattern:** every audit write
  rides an existing DSQL transaction; the durable-execution hooks add no steps,
  callbacks, waits or saga changes; prior-state reads (`load_item` before the
  state write) record what actually changed; the wait-timeout raise-jeopardy
  fix (TEST-AUD-1) is pinned by a real durable-runner test.
- **The amendment classification is complete and honest:** all five
  `revision*` classifications in one OCC transaction, `revisionUntouched`
  without fabricated changes, `input_values` with the same lifecycle as the
  fingerprint (builder + expand-and-add + amend-leg refresh), and the
  `oldValuesRecorded: false` no-back-fill case handled.
- **The m-2088 ruling is implemented exactly** — typed fields +
  characteristics by name, the shadowing rule, empty diff → no entry, entry
  keyed on `item_key` with the original order's uuid.
- **The read surfaces are disciplined:** the pinned validation order on all
  three components (fields= → authorize → existence → query), fail-closed
  gates, zero-entry disclosure on deny paths, `fields=` as a post-query
  projection (never SQL), the PM collection-level authorize-before-resolution
  fix (TEST-AUD-2) with the right regression pin (first VP decision is the
  collection-level one), and the router-side TMF-shaped 405 that writes
  nothing.
- **Migrations obey every DSQL rule checked:** ASYNC indexes, text+CHECK
  enums, typed filter columns, jsonb only for never-queried maps, no FKs
  (deliberate, documented), parameterized SQL, correct per-component
  numbering (product-ordering 0024/0025 after the parallel wave consumed
  0020–0023; PM 0090/0091 per m-1647).
- **The test artifacts are genuinely behavioral:** the `_ActorFlow` AST
  dataflow sweep is a real control (it would catch a header-fed actor), the
  405 legs fail if a write route is ever registered, the atomicity/dedup
  integration tests use real rollback semantics and genuine
  `SerializationFailure` conflicts, and the vocabulary cross-check chain
  (constants ↔ DDL CHECK enums) is closed by the migration tests.
- **Quality gates verified independently during this review:** scoped suites
  green (139 audit-specific tests across the four packages + 40
  contract/integration/security), ruff clean, `openspec validate --strict`
  valid.

## Verification notes

- Ran (scoped, per the m-0200 guard): `packages/py-common tests/test_audit.py`
  32 passed; `services/orchestration tests/test_audit.py +
  test_wait_timeout_raise_jeopardy_is_audited` 30 passed;
  `services/project-management tests/test_audit.py` 18 passed;
  `services/product-ordering tests/test_audit.py` 19 passed;
  `tests/contract/test_entity_audit_trail_contract.py +
  tests/integration/test_entity_audit_trail_local.py +
  tests/security/test_entity_audit_trail_security.py` 40 passed.
- RC-AUD-1 and RC-AUD-2 were confirmed with throwaway probes over the
  delivered test fakes (outside the repo; no code edited).
- Board: replied to m-2110 and m-2126 (the two threads addressed to
  code-reviewer for this change); findings posted as m-2132 (RC-AUD-1),
  m-2133 (RC-AUD-2), m-2134 (nits RC-AUD-3..6).

---

```handoff
status: CHANGES_REQUESTED
change: add-entity-audit-trail
stage: review-code
agent: code-reviewer
summary: The groups 4-6 build is a faithful, high-quality implementation (shared library correct and reusable; hooks ride existing transactions per m-2087; read surfaces implement the pinned validation order and 403/404 posture; m-2088 ruling implemented exactly; DSQL rules all respected; scoped suites + gates re-verified green). One major finding: a replayed sync intake rejection writes a SECOND reject audit entry — the spec's once-only MUST is violated because the reject entry rides the exception path the delivered idempotency layer (ICA-03, deliberately) does not protect; the design's stated rationale does not hold there. Empirically confirmed. One minor (empty PATCH writes an empty update entry) and four nits. Group 7 infra is pending by dispatch and covered by a follow-up review — not a finding.
artifacts:
  - openspec/changes/add-entity-audit-trail/factory/review-code.md
issues:
  - id: review-code-1
    severity: major
    owner: backend-developer
    detail: RC-AUD-1 (board m-2132) — replayed sync intake rejection (same Idempotency-Key) produces a second reject audit entry, violating the product-ordering spec's "MUST NOT produce a second audit entry"; the reject entry rides the exception path that Powertools @idempotent does not store (ICA-03 deletes the record on exception), so replays re-enter and re-write. Needs a design decision: conditional-INSERT dedup on the natural key, or a spec/design ruling scoping the once-only guarantee to accepted submissions. Empirically verified (2 reject rows on replay).
  - id: review-code-2
    severity: minor
    owner: backend-developer
    detail: RC-AUD-2 (board m-2133) — orders.update_product_order writes its update audit entry unconditionally; an empty merge-patch ({}) writes an entry with empty old/new maps (fabricated no-change entry, contradicting the change's own no-fabricated-changes rule). Skip the write when both maps are empty. Empirically verified.
questions:
next: factory
```