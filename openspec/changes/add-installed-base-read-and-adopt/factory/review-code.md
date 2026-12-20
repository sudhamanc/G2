# Code review: add-installed-base-read-and-adopt

Verdict: **PASS** (re-review of the RC-IB-1..6 fix cycle, commit `3264464c`;
all six findings verified fixed, regression pins mutation-checked).
Reviewer: code-reviewer · Date: 2026-12-19 · First review at git `038c6102`
(build `1c6624e2`, TEST-IB fixes `f7c70512` + `0e4edb50`, xfail lift `7daaa399`;
test stage PASS, `factory/test-report.md`).

## Re-review (RC-IB-1..6 fixes, commit `3264464c`, board m-2275)

All six findings verified fixed; each regression pin was mutation-checked
(the fix reverted in the working tree, the pin re-run, confirmed to fail,
then restored — tree clean afterwards):

- **RC-IB-1 (major) — fixed.** `_SELECT_DUE_ENTRIES` now joins
  `adoption_batch` and filters `b.state = 'inProgress'` — the design's SQL
  verbatim (design.md › Adoption lifecycle, lines 1181-1182); the explicit
  column list matches `_ENTRY_COLUMNS` exactly. The per-entry batch check in
  the sweeper is correctly demoted to a race guard. **Mutation check:** with
  the join removed, `test_sweeper_due_scan_not_starved_by_cancelled_batch_entries`
  fails (the live entry is unreachable) — the pin is sensitive.
- **RC-IB-2 (major, SR-C-1) — fixed.** `read_by_id` applies
  `quote(entry_id, safe="")` before interpolation; `_parse_entry` still
  compares against the **original** id (the server decodes the path). The
  `..%2FadoptionBatch` single-segment behavior (dots unreserved, `/`
  encoded → one segment, decoded to a literal id → 404) is documented in the
  test. **Mutation check:** with the encoding removed, all 7 crafted-id
  parametrizations fail — the pins are sensitive.
- **RC-IB-3 (minor) — fixed.** `_list_entries_core` validates the `batchId`
  filter as a UUID at the boundary → 400 `InvalidInput` naming the param;
  pinned on both sides (400 for `not-a-uuid`, 200 for a valid UUID).
- **RC-IB-4 (minor) — fixed.** The sweeper gains a third scan: `accepted`
  batches whose pending entries' `confirm_by` grace has passed (set at
  accept-creation, adoption.py:1087) are promoted via the extracted
  `promote_accepted_batch` (guarded transition + event, shared verbatim with
  the accept path) and dispatched. A batch inside its grace is never touched
  (boundary pin passes). **Mutation check:** with the stuck criterion
  disabled, `test_sweeper_recovers_stuck_accepted_batch` fails — sensitive.
  The per-batch entry read is N+1 but bounded by `SWEEPER_BATCH` and mirrors
  the rollup scan's pattern — acceptable for a scheduled sweeper.
- **RC-IB-5 (nit) — fixed.** The dead `guard_state` parameter is removed from
  `apply_adoption_confirmation`; all call sites (sweeper, callback,
  `apply_entry_dispatch_result`, tests) updated. The remaining `guard_state`
  matches are the pre-existing instruction-lifecycle path (a different
  function) — out of scope, untouched.
- **RC-IB-6 (nit) — fixed.** `_parse_read_at`'s docstring now matches the
  code (malformed stamp substituted with `now(UTC)`; acceptance not failed).

Risky spots from m-2275, checked: (a) the fakedb JOIN emulation is narrowly
scoped (single JOIN, qualified merged-row keys, asserts on unsupported WHERE
conditions so drift surfaces) and the production SQL is the design's verbatim
join — accepted; (b) the recovery scan's stuck criterion is correct (grace
set at accept-creation; fresh batches never touched, pinned); (c)
`promote_accepted_batch` is a verbatim extraction — the accept path's
behavior is unchanged (same guarded transition + event, same fallback guard);
(d) the `quote(safe="")` dot behavior is documented and pinned; (e) suites
verified per-package: **inventory-sync 310 passed, product-ordering 625
passed**; ruff check + format clean on all touched files; `mypy --strict`
clean on all touched source files.

No new findings. The review gate is closed; the change may proceed to test →
docs → deploy.

---

## First review (git `038c6102`) — superseded by the re-review above

Verdict was **CHANGES_REQUESTED** — 2 major, 2 minor, 2 nits (all now fixed;
recorded below as the audit trail).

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
status: PASS
change: add-installed-base-read-and-adopt
stage: review-code
agent: code-reviewer
summary: >
  Re-review of the RC-IB-1..6 fix cycle (commit 3264464c): all six findings
  verified fixed — the due-entry scan now carries the design's batch-state join
  (starvation pin mutation-checked), the installed-base read URL percent-encodes
  the caller-supplied id (all 7 crafted-id pins mutation-checked), the batchId
  filter answers 400 on non-UUID, a third sweeper scan recovers stuck-accepted
  batches (recovery pin mutation-checked, fresh-batch boundary pinned), the dead
  guard_state parameter is removed, and the _parse_read_at docstring matches the
  code. Suites green per-package (inventory-sync 310, product-ordering 625),
  ruff + mypy --strict clean on the touched files. No new findings; the review
  gate is closed.
artifacts:
  - openspec/changes/add-installed-base-read-and-adopt/factory/review-code.md
issues: []
questions: []
next: factory
```

---

## Infra review (build group 7 — commits `7f247a57` + `41720be3`, board m-2316 + m-2324)

Verdict: **PASS** — 0 blocker, 0 major, 0 minor, 2 nits (follow-up only).
Reviewer: code-reviewer · Date: 2026-12-19 · Scope: the CDK/infra work only
(the backend code review PASSed separately at `3264464c`; the security-reviewer's
Cedar verification is the deploy-stage clause per its deferral).

### Summary

All five exit criteria verified against the delivered code, the design
(`design.md › Security and IAM / › Configuration / › Integration`), the threat
model (TM-9/AR-1, SR-TM-1, TM-2) and the m-2317 arbitration. Independently
re-ran: `npx jest` (infra) **631/631 green**, `npx tsc --noEmit` clean. The
work is additive, well-commented (every grant and exclusion cites its design
section / threat-model item), and the test pins are behavior-level (synthesized
template assertions, not implementation snapshots).

### Exit-criteria verification

1. **Cedar actions + policies match design › Security and IAM.** ✓
   - `identity-stack.ts` registers the four actions with the design's exact
     `appliesTo` (readInstalledBase `[User,Client]`/InstalledBase;
     submitAdoptionBatch `[User,Client]`/AdoptionBatch; manageAdoptionBatch
     `[User]`/AdoptionBatch; viewAdoptionBatch `[User]`/`[AdoptionBatch,
     AdoptionEntry]`) + the three entity types; the resource-type strings match
     the delivered service's `authorize()` `resource=` values
     (`installed_base.py` / `adoption.py`). Pinned by the new identity-stack test.
   - The four seeded policies carry the camelCase role names per the m-2317
     arbitration (`orderOperations` / `integrationEngineer` / `admin`), matching
     the delivered Cognito groups (`identity-stack.ts:197/204`) and the working
     camelCase precedent (`orchestrationReadAccess` / `productOrderAuditReadAccess`).
   - **viewAdoptionBatch (SR-TM-1):** User-only, `customerProjectManager`
     deliberately absent, no `Client::` pin (system clients fail closed) — all
     three exclusions asserted `not.toContain` in the stack test.
   - **readInstalledBase client pin:** `props.productOrderingM2mClientId` is fed
     from `componentIdentities.productOrderingClientId` =
     `clientResource.getAttString('ClientId')` (a cross-stack token →
     `Fn::GetAtt`/`Fn::ImportValue` in the template, never a literal — the
     m-1252 pattern). The test pins the interpolated id in the statement and the
     audience env.
   - **Paren balance:** the design text (fixed in `a6d7df6c`) is balanced and
     the code matches it verbatim; the balanced-parens jest guard (the m-0015
     deploy-failure lesson) passes over all seven policies.
2. **Adoption queue + consumer grant set is least-privilege (TM-9/AR-1).** ✓
   - `adoptionQueue.grantSendMessages(submitterRole)` ONLY — the queue's
     resource policy admits no broader principal than the delivered intake queue
     (the adoption queue mirrors the intake pattern statement-for-statement:
     SSL-only DENY + the scoped submitter grant; the test collects EVERY
     `sqs:SendMessage` policy and asserts both queue ARNs appear via
     `Fn::GetAtt`, no wildcard).
   - The adoption consumer role carries DSQL (cluster-scoped) +
     `secretsmanager:GetSecretValue` scoped to the M2M secret path ONLY +
     `grantConsumeMessages` on queue + DLQ. The test asserts the negatives
     explicitly: no `lambda:InvokeFunction` (no durable execution), no
     `events:PutEvents` (publishes via the boundary), no `verifiedpermissions:`,
     no `dynamodb:`, no callback-secret scope (TM-IS-04). Env split pinned:
     JWT/Cedar/idempotency/callback-secret vars DROPPED, M2M/token/hub-seam vars
     RETAINED (the shared accept module dispatches on the queue path).
   - Queue topology: maxReceiveCount 5, retention 4d/14d, ESM batchSize 10 +
     ReportBatchItemFailures; one new SQS4 ack on the adoption DLQ mirroring the
     delivered intake-DLQ ack with a written reason.
3. **`GALAXY_INVENTORY_SYNC_API_URL` + timeout on the product-ordering API AND
   consumer.** ✓ Both functions carry `GALAXY_INVENTORY_SYNC_API_URL`
   (= `inventorySync.apiEndpoint`, the stack's `ApiEndpoint` output) +
   `GALAXY_INVENTORY_READ_TIMEOUT_S=10` (design default; below the 30 s budget —
   REV-IS-4); pinned on both sides in the product-ordering stack test. The
   bin reorder (InventorySync before ProductOrdering) is a one-way edge
   (ProductOrdering → InventorySync; InventorySync references no ProductOrdering
   output — the client-id prop comes from ComponentIdentities), so no CFN cycle;
   HubSeed still consumes `inventorySync.callbackUrl` +
   `callbackHmacSecretArn` and is declared after (ordering intact).
4. **Registry seeding (7.4).** ✓ `scripts/register-inventory-simulator.py`
   declares the six read operations idempotently: skip when all six are present,
   otherwise merge-patch (`application/merge-patch+json` — the contract's PATCH
   media type; `operations` is on the mutable allow-list, arrays replaced
   wholesale) preserving `applyInventoryUpdate` + appending the missing reads.
   Operation names match the backend's `READ_OPERATION_BY_ID` /
   `READ_OPERATION_LIST` exactly; paths match the simulator contract
   (`contracts/openapi/simulators/inventory.yaml`); `pathParams {id: id}` +
   `queryParams` identity mapping per design › Integration; names satisfy the
   save-time charset `^[A-Za-z0-9._-]{1,64}$`; no new `hub_caller` row (D12).
5. **camelCase rename complete; delivered policies untouched.** ✓ Commit
   `41720be3` touches only `inventory-sync-stack.ts` + its test. The four new
   policies + comments + test assertions are camelCase; the delivered
   `inventorySubmitUpdate` / `inventoryManageAssignment` statements are
   byte-identical to the pre-commit versions (diffed), and the billing-bridge /
   product-catalog / service-catalog hyphenated policies were last touched by
   earlier commits (still hyphenated — the pending platform-hygiene pass per
   m-2317). No exclusion disturbed by the rename (SR-TM-1 / TM-2 pins intact).

### Findings (nits — follow-up only, non-blocking)

- **RC-IB-7 — nit — stale hyphenated role prose in the identity-stack comment.**
  `infra/lib/identity-stack.ts:1013` (added in `7f247a57`): the new action
  registration comment says "the seeded policy pins only the order-operations
  role" — `41720be3` updated the inventory-sync comments but not this one.
  Comment-only; consistent with the codebase's existing hyphenated-prose comment
  convention (e.g. `identity-stack.ts:206/322/333`), and the design's
  camelCase-prose rule targets design docs, not code comments. Suggested fix:
  rename to `orderOperations` in the next hygiene pass. Owner: devops-engineer.
- **RC-IB-8 — nit — adoption env on the sweeper deviates from the design's
  Configuration table (documented).** The design table sets
  `GALAXY_INVENTORY_ADOPTION_MAX_ENTRIES` on API + adoption consumer only; the
  code sets both adoption vars on API + consumer + sweeper, with a code comment
  justifying it (the task's exit criterion names both on all three; the sweeper
  never accepts a batch and `config.py` defaults the var anyway — verified:
  `DEFAULT_ADOPTION_MAX_ENTRIES = 200`). Harmless no-op; either align the design
  table or leave as-is. Owner: technical-designer (design alignment) — no code
  change needed.

### Notes (not findings)

- The adoption queue's `visibilityTimeout` (300 s) is deliberately below the
  worst-case batch ceiling (10 × 60 s = 600 s); the code comment documents the
  trade-off and redelivery safety rests on `UNIQUE(idempotency_key)` (the
  design's stated cross-entry guard). Consistent with the design's idempotency
  posture — recorded so it reads as a decision, not an oversight.
- The simulator needs no CDK change (exit-criterion claim verified): the
  additive GET collection routes, `/_sim/inventory/seed` and the scenario-enum
  extension ride the delivered `/{proxy+}` ANY route
  (`inventory-simulator-stack.ts:206-207`) → the same router Lambda; no new
  secret, no new IAM.
- The `ROLE-NAME NOTE` + `BUILD-STAGE CEDAR VERIFICATION` comment blocks are
  exactly the right kind of deploy-smoke checklist for the security-reviewer's
  deferred Cedar verification (task 10.2): accept orderOperations, deny
  customerProjectManager 403 on viewAdoptionBatch (SR-TM-1 regression pin),
  deny system clients on manageAdoptionBatch, accept the PO M2M client on
  readInstalledBase.

### What was done well

- Every non-obvious grant, exclusion and env decision cites its design section
  or threat-model item inline — the least-privilege table is readable straight
  off the stack.
- The balanced-parens guard earned its keep twice (the design's own unbalanced
  text was caught at test time, not deploy time).
- Test pins assert synthesized-template behavior (queue ARNs in SendMessage
  grants, negative IAM assertions, env splits) rather than snapshots — they
  would catch a privilege creep, not just a rename.
- Scope discipline on `41720be3`: the rename touched exactly the four new
  policies + comments + tests; the delivered hyphenated policies are verifiably
  byte-identical, and the pending platform-hygiene pass is documented in-code.

## Handoff

```handoff
status: PASS
change: add-installed-base-read-and-adopt
stage: review-code
agent: code-reviewer
summary: >
  Infra review of build group 7 (commits 7f247a57 + 41720be3, board m-2316 +
  m-2324): all five exit criteria verified — the four Cedar actions/policies
  match design › Security and IAM with camelCase role names per the m-2317
  arbitration (viewAdoptionBatch excludes customerProjectManager + system
  clients per SR-TM-1; readInstalledBase pins the product-ordering M2M client
  via a cross-stack token, never a literal); the adoption queue + consumer grant
  set is least-privilege (SendMessage only to the submitter role, no
  lambda:InvokeFunction / events:PutEvents / VP / callback secret — TM-9/AR-1);
  GALAXY_INVENTORY_SYNC_API_URL + timeout on the product-ordering API AND
  consumer; the registry seeding declares the six read operations idempotently
  with no new hub_caller row; and the camelCase rename left the delivered
  hyphenated policies byte-identical. jest infra 631/631 + tsc clean re-run
  independently. Two nits for follow-up (stale hyphenated comment prose in
  identity-stack.ts; the sweeper adoption-env deviation is documented and
  harmless). m-2316 + m-2324 answered in-thread.
artifacts:
  - openspec/changes/add-installed-base-read-and-adopt/factory/review-code.md
issues: []
questions: []
next: factory
```

---

## Docs review (tasks 9.1–9.2, commit `ad8e5182`, board m-2336)

Verdict: **PASS** — the four READMEs, the runbook §3s + teardown additions,
the CHANGELOG entry and the demo script all match the delivered
code/contracts/infra. One nit for follow-up (below); no blocker/major.

Scope: the docs commit `ad8e5182` only (10 files, +1085/−78). The live
dev dry-run is deferred to deploy 10.2, so every documented command was
judged against the delivered code, contracts and infra — not a live
environment (the established add-inventory-sync precedent).

### Demo script (`docs/demo/add-installed-base-read-and-adopt.md`)

All five risky spots named in m-2336 verified against the delivered code:

1. **Submission record shape** — `_submission_resource`
   (`simulators/cpq/src/cpq_simulator/router.py:1486`) exposes
   `status`/`responseStatus`/`responseBody`/`orderId`; the demo's
   `verdict()` jq matches. A non-retryable 4xx is recorded `rejected` with
   the target's TMF error body (router.py:1303-1319) — the body carries
   `message` at the top level (`packages/py-common/src/galaxy_common/tmf.py:99`),
   so `.responseBody.message` resolves. 503 is retryable
   (`domain.py:551-557`) and lands `failed` after the attempts exhaust
   (router.py:1283-1301) — step 3's expected `failed`/503 is right.
2. **`tpl-adoption-migration-50`** carries `adoptionBatch` and **no**
   `productOrder` (`seed.py:675-684`); `_template_resource` serves both keys
   (router.py:691-707), so the demo's `jq '.adoptionBatch'` works. The
   lifecycle templates (`seed.py:645-668`) cite the demo entry ids
   `svc-seed-0001` / `svc-seed-terminated-0001` and the lifecycle-demo spec
   `ee2ff0aa-fe4d-5c52-a316-25bac14436df` — matching the setup section and
   the ProductCatalog ContentSeed (`product_catalog/seed.py:84,204`).
3. **Seed request shape** — the demo's `{entries: [{inventoryType, customerId,
   siteId, id, item}]}` matches `_SEED_ENTRY_KEYS` exactly
   (`simulators/inventory/src/inventory_simulator/router.py:409`); the
   response `{seeded, heldIds}` (router.py:560) supports the demo's
   `jq '{seeded}'`.
4. **Adopted-entry jq filter** — the adoption body stamps
   `galaxyAdoptionBatchId` into `serviceCharacteristic`
   (`adoption.py:247-306`), the held item carries it
   (`apply.py:468-515`), and `list_items` sorts `createdAt` **descending**
   (`store.py:359`) — so `limit=5` on `cust-1` returns the (newer) adopted
   entries first and the filter resolves. The `inv-` id prefix matches
   `domain.py:114-120`.
5. **Step-5 direct productOrder POST** — the template payload is the same
   shape the CPQ simulator forwards to product-ordering; the demo performs
   the `{{externalId}}` substitution manually (`ext-adopted-1`) and swaps the
   entry id. The adopted entry is `state: active` (`apply.py:510` + the
   adoption body's `state: active`), so lifecycle validation passes; the
   `Idempotency-Key` header is present; the recorded reference shape
   `{id, inventoryType, sourceSystem, readAt}` matches
   `orders.py:304-316`.

Also checked: the listener registration (`component=inventory-sync`,
`sqs:<consumerId>`) follows the delivered event-hub contract and the m-0082
precedent; the cleanup claim (reset clears seeded entries) matches the
simulator README + store; the status note's contract versions (inventory-sync
1.1.0, product-ordering 1.3.0, simulators/inventory 1.1.0) match the files.

### Runbook §3s + teardown (`docs/runbooks/deploy-dev.md`)

- **Deploy order** matches design › Migration Plan steps 1–5 and the
  `infra/bin/galaxy.ts` wiring (ProductOrdering consumes InventorySync's
  `apiEndpoint`; InventorySync before ProductOrdering, no CFN cycle).
- **Smoke legs** (13) match design › Migration Plan step 6 and task 10.2
  leg-for-leg, including the four pinned Cedar cases (8.2).
- **Stack facts** all verified against `infra/lib/inventory-sync-stack.ts`:
  queue `galaxy-dev-inventory-adoption-intake` + DLQ (maxReceiveCount 5),
  `sqs:SendMessage` only to the submitter role (TM-9/AR-1),
  `GALAXY_INVENTORY_ADOPTION_MAX_ENTRIES=200` / `_CHUNK=10` on API + consumer
  + sweeper, `GALAXY_AUTH_AUDIENCE` += the product-ordering M2M client id
  (CDK prop, never a literal — m-1252), outputs `AdoptionIntakeQueueUrl` /
  `AdoptionIntakeQueueArn` / `AdoptionConsumerRoleArn`, the four Cedar policy
  names (`name/inventory{ReadInstalledBase,SubmitAdoptionBatch,ManageAdoptionBatch,ViewAdoptionBatch}`),
  and the four Cedar-schema actions in `identity-stack.ts:1023-1032`.
- **ProductOrdering env** `GALAXY_INVENTORY_SYNC_API_URL` +
  `GALAXY_INVENTORY_READ_TIMEOUT_S=10` on **both** functions
  (`product-ordering-stack.ts:507-508,648-649`) — the m-1254 lesson is
  honoured.
- **Registry seeding** — `scripts/register-inventory-simulator.py` exists,
  declares the six read operations idempotently, no new `hub_caller` row.
- **Teardown additions** match the stack: adoption tables in the DROP list
  (correct order — entry before batch), the four new Cedar policies, the
  adoption queue + consumer, the audience addition noted as stack env.

### READMEs

- **inventory-sync** — the 26-operation count is right (13 delivered + 6
  installed-base + 7 adoption); the sweeper extension text matches
  `sweeper.py` + `repository.py:1327-1342` (the RC-IB-1 batch-state filter is
  in the due query, per-entry re-check is the race guard); the error-model
  rows match the code (`SourceSystemUnavailable`, `NoSourceOfTruthAssigned`,
  `PastPointOfNoReturn`, `StateConflict`); the config table matches the
  stack; migrations `0014..0033` all exist (20 files, one DDL statement each).
- **product-ordering** — the RC-IB-2 URL-encoding claim is real
  (`installed_base.py:263-271`, `quote(entry_id, safe="")`); the per-type
  state fields (`status`/`state`/`usageState`) match `installed_base.py:71-75`;
  migrations `0020..0023` (four nullable columns) + `0024..0025` (audit trail)
  exist; the validation mapping table matches `accept.py:595-646` +
  `installed_base.py` (404 → 400, 400 NoSourceOfTruthAssigned → 503, etc.);
  the pipeline position (routing → catalog → lifecycle → agreement →
  transaction) matches `accept.py`.
- **integration-hub** — the ADR-0025 section matches `invoke.py` (step 4c,
  `quote(value, safe="")`, falsy-zero pin, SSRF guard on the fully-built URL)
  and `registry.py:398-426` (name charset `^[A-Za-z0-9._-]{1,64}$`, queue
  transport rejected, empty field name rejected); `docs/adr/0025-…` exists.
- **simulators/inventory** — the read surface, seeding control (1–500,
  merge-by-id, cleared by reset), read scenarios and adoption keying all
  match the router/store/domain code.

### Role names (m-2317)

No hyphenated role identifier appears in any line **added** by `ad8e5182`
(grepped the diff); 15 camelCase usages (`orderOperations` /
`integrationEngineer` / `customerProjectManager`). The hyphenated prose that
remains in the READMEs/runbook is pre-existing text describing the *delivered*
hyphenated policies (the pending platform-hygiene pass per m-2317) — correct
to leave.

### Findings (nits — follow-up only, non-blocking)

- **RC-IB-9 — nit — the inventory-sync README undercounts the new async
  indexes.** `services/inventory-sync/README.md` (Data model section):
  "`0014..0033` the adoption additions — `adoption_batch` + `adoption_entry` +
  **five** async indexes, the additive fallout/projection column changes…".
  The range holds **six** async indexes: 0016–0020 (five on the adoption
  tables) **plus** `0033_idx_inventory_projection_adoption_entry` — an index
  on `inventory_projection`, which the "column changes" phrase does not cover.
  Why it matters: a reader reconciling the migration list against the README
  sees a phantom missing index. Fix: "five async indexes on the two new tables
  + the projection's adoption-entry lookup index (0033)". Owner: tech-writer.

### What was done well

- The demo script is genuinely runnable: every jq filter, header and expected
  status was derived from the delivered code, not from the design's intent —
  the `createdAt`-descending read ordering (which makes the step-5 adopted-entry
  filter work) is a subtle dependency the doc gets right.
- The runbook's smoke legs are a leg-for-leg mirror of task 10.2 — the deploy
  stage can execute them without re-deriving anything.
- The READMEs cite their evidence (board rulings m-0025/m-1252, threat-model
  items SR-TM-1/SR-TM-2/TM-13/TM-17/TM-20, RC-IB fixes) inline, so a reviewer
  can trace every claim to its source.
- The status notes are honest: the docs carry the "dry-run happens in deploy
  10.2" caveat rather than claiming live verification.

## Handoff

```handoff
status: PASS
change: add-installed-base-read-and-adopt
stage: review-code
agent: code-reviewer
summary: >
  Docs review of commit ad8e5182 (tasks 9.1-9.2, board m-2336): the four
  READMEs, runbook §3s + teardown, CHANGELOG and demo script all match the
  delivered code/contracts/infra. All five risky spots named in m-2336 verified
  (submission record shape, the adoption template, the seed request, the
  adopted-entry jq filter incl. the createdAt-descending ordering that makes
  it work, and the step-5 direct POST); the 13 smoke legs mirror task 10.2
  leg-for-leg; every stack fact (queue, env, outputs, Cedar policy names,
  both-functions env wiring) checked against infra/lib; no hyphenated role
  identifiers in any added line (m-2317 holds). One nit (RC-IB-9: the
  inventory-sync README undercounts the new async indexes — 0033 unlisted).
  The live dev dry-run remains deferred to deploy 10.2. m-2336 answered
  in-thread.
artifacts:
  - openspec/changes/add-installed-base-read-and-adopt/factory/review-code.md
issues: []
questions: []
next: factory
```