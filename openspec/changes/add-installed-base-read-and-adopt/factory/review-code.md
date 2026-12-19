# Code review: add-installed-base-read-and-adopt

Verdict: **CHANGES_REQUESTED** — 2 major, 2 minor, 2 nits.
Reviewer: code-reviewer · Date: 2026-12-19 · Reviewed at git `038c6102`
(build `1c6624e2`, TEST-IB fixes `f7c70512` + `0e4edb50`, xfail lift `7daaa399`;
test stage PASS, `factory/test-report.md`).

## Summary

The change is large (~9,300 added lines across four surfaces) but well-built and
faithful to the design: the hub `queryParams` substitution (ADR-0025) is correct
and defensively pinned (falsy-zero, URL-encoding, SSRF on the fully-built URL,
save-time charset/name validation, queue-transport rejection); the adoption
family follows the delivered instruction lifecycle with guarded transitions,
parameterized SQL, closed `extra="forbid"` models, fresh-state rollup recomputation
and one-event-per-committed-transition; product-ordering's lifecycle validation
sits at the designed pipeline position with clean TMF error hygiene; the simulator
read surface is side-effect-free, admin/api-key gated and scenario-governed.
Migrations match the design DDL (text+CHECK, ASYNC indexes, NOT VALID + async
validate, one DDL per file). ruff + mypy --strict clean on the changed packages;
no `print`, no secrets, no orphan TODOs.

Two **major** defects block the verdict, both demonstrated (not theoretical):

1. **RC-IB-1** — the sweeper's due-entry scan has no batch-state filter, so
   entries of **cancelled** batches (which cancel leaves `pending` with a past
   `confirm_by`, forever due) permanently occupy the `LIMIT 50` page and starve
   reconciliation of every live batch. Proven with the real repository code:
   one cancelled 50-entry batch fills the page; a live inProgress batch's entry
   is unreachable.
2. **RC-IB-2** — `InstalledBaseClient.read_by_id` interpolates the caller-
   supplied `entry_id` into the URL **without percent-encoding**, so a reference
   id containing `?`/`#`/`/` changes the effective request: `svc-1?x=2` validates
   entry `svc-1` while the order records `svc-1?x=2` (a validation bypass + a
   recorded reference that names an entry that does not exist), and `../`
   traversal reaches other inventory-sync routes (currently blocked only by
   Cedar). Same defect class the threat model pinned for the hub (TM-13).

The minors and nits are listed for follow-up; none blocks on their own.

## Findings

### RC-IB-1 — major — sweeper due-scan starvation by cancelled-batch entries

- **File:** `services/inventory-sync/src/inventory_sync/repository.py:1012-1019`
  (`_SELECT_DUE_ENTRIES` / `list_due_adoption_entries`), consumed by
  `services/inventory-sync/src/inventory_sync/sweeper.py:237-256`.
- **Problem:** the due-entry query is
  `WHERE state = ANY(pending,dispatched) AND confirm_by < now() ORDER BY confirm_by LIMIT 50`
  with **no batch-state filter**. The design's own SQL (design.md › Adoption
  lifecycle, sweeper extension) joins `adoption_batch` and filters
  `b.state = 'inProgress'`; the implementation defers the batch check to the
  caller (per-entry `load_adoption_batch` → skip non-`inProgress`). But cancel
  (`cancel_adoption_batch_cmd`) leaves the batch's entries **untouched** — they
  stay `pending` with `confirm_by = created_at + dispatch_grace_s`, i.e.
  **permanently due**. Ordered oldest-deadline-first, those dead entries fill
  the bounded page before any live entry is reached.
- **Why it matters:** the sweeper is the **only** recovery mechanism for
  undispatched/late-confirmed adoption entries. Every cancelled batch adds its
  pending entries to the dead set permanently; one cancelled 50-entry batch (or
  the accumulation of several smaller ones) starves **all** live batches —
  entries never dispatch, never confirm, never fail. Silent, unbounded, and it
  grows with every cancellation. Demonstrated with the real repository code:
  page = 50 dead entries, 0 live entries reachable.
- **Suggested fix:** add the batch-state filter to the due query as the design
  specifies (join `adoption_batch`, `b.state = 'inProgress'`), or clear/advance
  `confirm_by` (or mark entries) when a batch is cancelled. Add a regression pin:
  a cancelled batch with ≥ `SWEEPER_BATCH` due entries must not prevent a live
  inProgress batch's entry from being reconciled.
- **Owner:** backend-developer.

### RC-IB-2 — major — installed-base read URL built from an unencoded caller-supplied id

- **File:** `services/product-ordering/src/product_ordering/installed_base.py:260-263`
  (`InstalledBaseClient.read_by_id`).
- **Problem:** `url = f"{base}{path}/installedBase/{type}Inventory/{entry_id}"`
  interpolates `entry_id` (caller-supplied via the TMF622 item's
  `installedBaseReference.id`; the contract and Pydantic model bound it only by
  `minLength: 1`, no pattern) **without percent-encoding**. Demonstrated:
  `entry_id = "svc-1?x=2"` produces
  `…/installedBase/serviceInventory/svc-1?x=2` — inventory-sync's item handler
  reads the path segment `svc-1`, so the platform validates entry `svc-1` while
  the order **records** `svc-1?x=2`: a reference to an entry that does not
  exists is accepted (the spec requires the referenced entry to exist and be
  `active`), and the recorded reference is unusable downstream (change 12 acts
  on it). `entry_id = "../adoptionBatch"` traverses to other inventory-sync
  routes — currently blocked only by the Cedar gate (403 → 503), not by the
  client.
- **Why it matters:** this defeats the change's core guarantee — binding a
  lifecycle order to a specific live entry — for a whole class of inputs, and
  it is the same defect class the threat model treated as a pinned carry-forward
  for the hub (TM-13, `quote(value, safe="")`). The hub fixed this class for its
  own substitution; this new edge (product-ordering → inventory-sync, a direct
  M2M call that builds its own URL) reintroduced it.
- **Suggested fix:** `quote(entry_id, safe="")` before interpolation (and reject
  or encode any residual `/ ? # @ :`), plus a regression pin asserting the
  request URL's path segment is exactly the encoded id for crafted values
  (`svc-1?x=2`, `../adoptionBatch`, `a#b`).
- **Owner:** backend-developer.

### RC-IB-3 — minor — `GET /adoptionEntry?batchId=<non-uuid>` answers 500

- **File:** `services/inventory-sync/src/inventory_sync/adoption.py:1607`
  (`_list_entries_core`) → `repository.py:981` (`batch_id = %s`).
- **Problem:** the `batchId` filter is contract-declared as a plain string
  (`minLength: 1, maxLength: 256`, no uuid format) and is passed straight into
  a `uuid`-column comparison. A schema-valid non-UUID value raises a Postgres
  uuid-cast `DataError` → contained 500, instead of the design's 400
  `InvalidInput` (or an empty result). The by-id handlers validate the UUID
  (`_get_batch_core`, `_get_entry_core`) but the collection filter does not.
- **Why it matters:** a schema-valid request must never 500 (the design's error
  model: 400 `InvalidInput` for malformed input); it is also the only new
  filter parameter without a boundary validation.
- **Suggested fix:** validate the UUID in `_list_entries_core` (400 naming the
  param) or cast-compare as text; pin the 400.
- **Owner:** backend-developer.

### RC-IB-4 — minor — a batch whose dispatch gate fails is stuck `accepted` forever

- **File:** `services/inventory-sync/src/inventory_sync/adoption.py:1129-1146`
  (the `accepted → inProgress` gate) + `sweeper.py` (both scans require
  `inProgress`).
- **Problem:** if the gate transaction fails (OCC exhaustion or a transient DSQL
  error — the accept transaction has already committed by then), the batch stays
  `accepted` with undispatchable `pending` entries. The sweeper's due scan skips
  entries of non-`inProgress` batches and the rollup scan lists only `inProgress`
  batches, so nothing ever recovers it; a same-key resubmission returns the
  original stuck batch via the duplicate-key path. The delivered instruction
  path self-heals here (its sweeper reconciles `accepted` instructions directly);
  the adoption path has no equivalent.
- **Why it matters:** a rare-but-real failure mode leaves a batch permanently
  stuck with no operator-visible recovery; the client sees 500 then a 201 for a
  batch that will never run.
- **Suggested fix:** have the sweeper also reconcile `accepted` batches (attempt
  the gate or fail them), or add a stuck-`accepted` recovery leg; pin the
  recovery.
- **Owner:** backend-developer.

### RC-IB-5 — nit — dead `guard_state` parameter on `apply_adoption_confirmation`

- **File:** `services/inventory-sync/src/inventory_sync/adoption.py:450-469`.
- **Problem:** the parameter is declared and documented ("`dispatched` … or
  `pending`") but never read — the body branches on the fresh DB state
  (`fresh["state"]`). Three call sites pass it, implying it matters.
- **Suggested fix:** remove the parameter (the fresh-state branch is the real
  guard) or use it as an assertion; either way the documented contract should
  match the code.
- **Owner:** backend-developer.

### RC-IB-6 — nit — `_parse_read_at` docstring contradicts its behavior

- **File:** `services/product-ordering/src/product_ordering/accept.py:635-644`.
- **Problem:** the docstring says a malformed `readAt` "fail[s] the acceptance
  cleanly", but the code silently substitutes `datetime.now(UTC)`. Practical
  risk is negligible (`readAt` is inventory-sync's own ISO stamp), but the
  docstring is wrong and the silent substitution is undocumented behavior.
- **Suggested fix:** align the docstring with the code (or fail cleanly as the
  docstring claims).
- **Owner:** backend-developer.

## Notes (not findings)

- **m-1845 (open challenge, technical-designer — noted, not failed, per the
  handoff):** the hub seam's `InvokeResult` carries no target response headers,
  so installed-base collection totals are derived — `X-Result-Count` exact,
  `X-Total-Count` a lower bound (`offset + limit`) on full pages. One sub-edge
  worth recording for the design sign-off: an **empty page** (`len < limit`)
  reports `total = offset + 0`, which **over-reports** when the true total is
  below the offset (it is an upper bound there, not a lower bound). Both are
  inherent to the seam; the interpretation should be confirmed or a contract
  change ruled on in m-1845.
- **By-id 404 recovery** parses the hub's `target responded 404` message (the
  seam's `ConnectorError` collapses the 4xx band — the only signal it carries).
  Documented in `installed_base.py`'s module docstring; acceptable, but a future
  seam change to that message would silently turn 404s into 503s — worth a
  follow-up to carry the status as a field rather than message text.
- **Rollup `partial` re-evaluation** (m-1846 risky spot (a)): the design's
  pseudocode lists `partial` as rollup-terminal, but the retry section requires
  `partial → completed`; the implementation re-evaluates from
  `{accepted, inProgress, partial}` with an unresolved-entries guard. This
  resolves the design's internal contradiction in favor of the more specific
  requirement and is consistent + tested (`test_rollup_matrix`); the design
  pseudocode should be corrected to match (technical-designer, docs follow-up).
- **Cancel guard table** follows the contract (`inProgress → PastPointOfNoReturn`,
  rolled-up → `StateConflict`) over the task's looser "any other state →
  PastPointOfNoReturn" (m-1846 risky spot (d)) — correct; the contract is the
  oracle.

## What was done well

- The hub `queryParams` substitution is a model of defensive design: falsy-zero
  pinned at three layers, bools/non-scalars omitted, sorted deterministic order,
  `quote(value, safe="")`, SSRF guard on the fully-built URL, save-time charset
  bound mirroring `pathParams`, queue-transport rejection, and backward
  compatibility pinned by unchanged-behavior tests.
- The adoption lifecycle genuinely follows the delivered instruction pattern:
  guarded transitions everywhere, parameterized SQL only, closed Pydantic models
  (`extra="forbid"`), fresh-state rollup recomputation under OCC retry, one
  event per committed transition, the divergence record for the cancel-vs-dispatch
  race, and the same per-entry idempotency key across resubmission/retry/sweeper.
- Error hygiene is consistent: 400/503 bodies name item/entry/system/reason only,
  never the target's body (TM-20 leak tests pin it); the read surface has no code
  path to the projection (grep-pinned).
- The test stage is honest and thorough: 42/42 scenarios traced to named tests,
  the three seed defects genuinely fixed and the pins reworked to assert the
  fixed behavior (not weakened), the seed-op exclusion reframed as harness
  isolation with the poisoning re-verified, and the deploy-gated legs clearly
  marked.
- Migrations are DSQL-idiomatic (text+CHECK enums, ASYNC indexes, NOT VALID +
  async validate, one DDL per file, typed filter columns, `payload` the sole
  jsonb).

## Handoff

```handoff
status: CHANGES_REQUESTED
change: add-installed-base-read-and-adopt
stage: review-code
agent: code-reviewer
summary: >
  The installed-base implementation is faithful to the design and well-tested,
  but two major defects block the verdict: the sweeper's due-entry scan lacks the
  batch-state filter the design specifies, so cancelled-batch entries permanently
  starve reconciliation of live batches (demonstrated), and the installed-base
  read client builds its URL from an unencoded caller-supplied entry id, allowing
  a lifecycle order to be validated against one entry while recording another
  (demonstrated; the TM-13 class the threat model pinned for the hub). Two minors
  (a 500 on a non-UUID batchId filter; a stuck-accepted batch with no recovery)
  and two nits are listed for follow-up. m-1845 (derived totals) is noted, not
  failed, per the handoff.
artifacts:
  - openspec/changes/add-installed-base-read-and-adopt/factory/review-code.md
issues:
  - id: RC-IB-1
    severity: major
    owner: backend-developer
    detail: >
      services/inventory-sync/src/inventory_sync/repository.py:1012-1019 — the
      sweeper due-entry scan has no batch-state filter (the design's SQL joins
      adoption_batch WHERE b.state='inProgress'); cancelled-batch entries stay
      pending and permanently due, filling the LIMIT 50 page and starving live
      batches. Add the join/filter (or clear confirm_by on cancel) + a regression
      pin.
  - id: RC-IB-2
    severity: major
    owner: backend-developer
    detail: >
      services/product-ordering/src/product_ordering/installed_base.py:260-263 —
      InstalledBaseClient.read_by_id interpolates entry_id into the URL without
      percent-encoding; a crafted reference id (svc-1?x=2, ../adoptionBatch)
      validates one entry while recording another / traverses routes. Encode with
      quote(entry_id, safe="") + a regression pin (TM-13 class).
  - id: RC-IB-3
    severity: minor
    owner: backend-developer
    detail: >
      services/inventory-sync/src/inventory_sync/adoption.py:1607 — the
      adoptionEntry batchId filter passes a non-UUID string to a uuid-column
      comparison → 500 on schema-valid input; validate/400 at the boundary.
  - id: RC-IB-4
    severity: minor
    owner: backend-developer
    detail: >
      services/inventory-sync/src/inventory_sync/adoption.py:1129-1146 + sweeper.py —
      a batch whose accepted→inProgress gate fails is stuck accepted forever (both
      sweeper scans require inProgress; same-key resubmission returns the stuck
      batch); add a recovery leg.
  - id: RC-IB-5
    severity: minor
    owner: backend-developer
    detail: >
      services/inventory-sync/src/inventory_sync/adoption.py:450-469 — the
      guard_state parameter of apply_adoption_confirmation is declared/documented
      but never read; remove it or use it.
  - id: RC-IB-6
    severity: minor
    owner: backend-developer
    detail: >
      services/product-ordering/src/product_ordering/accept.py:635-644 —
      _parse_read_at's docstring says it fails acceptance cleanly on a malformed
      stamp but the code substitutes now(); align docstring with behavior.
questions: []
next: factory
```