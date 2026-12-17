# Test report: add-entity-audit-trail

Verdict: **PASS**
Run: 2026-12-17T16:21Z (regression re-test #2 — RC-AUD fix pass) · git 2f0ef600 (main)
Prior runs: 2026-12-17T15:59Z · git 49b07028 — PASS (TEST-AUD-1/2 resolved);
2026-12-17T15:38Z · git aca51013 — CHANGES_REQUESTED (TEST-AUD-1 major,
TEST-AUD-2 minor)

**Regression re-test #2 (this run — RC-AUD-1/2 + nit fixes, commit 3cb25710):**
the deferred full-suite / contract / integration / security verification is
**complete and green**. The RC-AUD-1 regression pins
(`test_replayed_rejection_folds_into_one_entry`,
`test_different_reason_rejection_is_still_recorded`) and the RC-AUD-2 pin
(`test_empty_merge_patch_writes_no_update_entry`) **pass**; the full
product-ordering suite (618, exercises the amended fakedb), the full py-common
suite (399, `write_if_absent`), the audit contract/integration/security suites
(40) and all three Schemathesis contract suites (113 / 137+23xfail / 73) re-ran
**green** with the fixes; coverage stays ≥ 80% on all four changed packages.
The verdict **stays PASS**. Detail in §3 "Regression re-run #2".

**Regression re-test #1 (15:59Z run):** both defects are **confirmed fixed** and
the verdict flips to **PASS**.

- **TEST-AUD-1 (major) — RESOLVED.** `item_execution._make_raise_jeopardy` now
  writes one `jeopardyRaised` audit entry (system actor via `audit.system_actor()`,
  timer context `{reason: wait-timeout, stepId, waitSeconds}`, old/new jeopardy
  flag from the **actual prior state**) inside the step's existing DSQL
  transaction (commit 9a652b2a). The design hook-table row enumerates the site
  (commit 49b07028), so the V-6 sweep now classifies it as **hooked** — zero
  unenumerated mutating sites remain (§2). Pinned by
  `services/orchestration/tests/workflows/test_item_execution.py::test_wait_timeout_raise_jeopardy_is_audited`
  (real durable handler through the DurableFunctionTestRunner — PASSED here).
- **TEST-AUD-2 (minor) — RESOLVED.** `reads.list_audit_record` (project-management)
  now makes the collection-level `readProjectData` decision **before** entity
  resolution, so a policy-denied caller probing an unknown `entityId` gets **403,
  not 404** — the existence oracle is gone (commit 9a652b2a). Pinned by
  `services/project-management/tests/test_audit.py::test_denied_caller_probing_unknown_entity_gets_403_not_404`
  (PASSED here); the existing 404 (PM + unknown entity) and 403 (PM + unassigned
  customer) ordering legs are unchanged and still pass.

The build (groups 4–6: orchestration, project-management, product-ordering audit
tables + write hooks + read surfaces) is **functionally complete and high
quality**: all 36 spec-delta scenarios trace to passing tests, every suite is
green, coverage is ≥ 80% on all four changed packages, and lint / contract lint /
`openspec validate --strict` pass. No open blocker or major defects remain.

---

## 1. Traceability matrix (36 scenarios)

The design text says 37 scenarios; the spec deltas carry **36**
(product-ordering 12 + project-management 10 + orchestration 14) — the design's
"37" is an off-by-one, corrected on the board (m-1721) and recorded here per
task 8.1. Every scenario maps to ≥ 1 **passing** test.

### product-ordering (12)

| # | Requirement › Scenario | Test(s) | Result |
|---|---|---|---|
| 1 | Immutable trail › **An item date change is auditable** | `services/product-ordering/tests/test_audit.py::test_item_date_change_is_auditable` (m-2088 ruling: the date rides the `requestedCompletionDate` `productCharacteristic`; the per-item `update` entry carries old/new; `test_unchanged_revision_item_produces_no_update_entry` pins empty-diff → no entry; `test_revision_item_diffs_pure_rules` pins the shadowing rule) | ✅ |
| 2 | Immutable trail › **A PII-bearing field is redacted, not stored** | `test_pii_bearing_field_is_redacted_not_stored`; `packages/py-common/tests/test_audit.py::test_contact_email_redacted_both_sides_any_depth` (+ `test_phone_extension_matched_via_substring`, `test_addresses_are_not_redacted`) | ✅ |
| 3 | Immutable trail › **Entries cannot be modified or deleted** | `test_entries_cannot_be_modified_or_deleted` (405 per write method, entry set unchanged); `tests/contract/test_entity_audit_trail_contract.py::test_product_ordering_audit_record_write_methods_are_tmf_405[POST/PUT/PATCH/DELETE]` | ✅ |
| 4 | Sync/async intake once › **An async order records the submitting system** | `test_async_order_records_the_submitting_system` (actor `cpq-sim`/system, correlation id of the accepted message); `test_sync_create_records_the_verified_caller` | ✅ |
| 5 | Sync/async intake once › **A replayed submission does not duplicate the entry** | `test_replayed_submission_does_not_duplicate_the_entry`; `tests/integration/test_entity_audit_trail_local.py::test_product_ordering_sync_replay_produces_one_create_entry` | ✅ |
| 6 | Cancellation/revision/rejection › **A cancellation is fully traceable** | `test_cancellation_is_fully_traceable` (one `stateChange` per transition, last names the reason) | ✅ |
| 7 | Cancellation/revision/rejection › **A revision records what changed** | `test_revision_records_what_changed` (revise + per-item changes incl. the added item) | ✅ |
| 8 | Cancellation/revision/rejection › **A rejected order records its reason** | `test_rejected_order_records_its_reason`; `test_catalog_unavailable_503_produces_no_reject_entry` (503s are not rejections) | ✅ |
| 9 | Queryable TMF630 › **An auditor retrieves an item's history** | `test_auditor_retrieves_an_item_history` (action filter, newest first, paging headers); `tests/contract/test_entity_audit_trail_contract.py::test_product_ordering_audit_record_paging_and_ordering` | ✅ |
| 10 | Queryable TMF630 › **History is filtered by time window** | `test_history_filtered_by_time_window` | ✅ |
| 11 | Queryable TMF630 › **An unauthorized caller is refused** | `test_unauthorized_caller_is_refused` (403, no entries); `tests/security/test_entity_audit_trail_security.py::test_denied_caller_is_refused_with_zero_entries[product-ordering]`, `::test_vp_outage_fails_closed_with_zero_entries[product-ordering]`, `::test_unauthenticated_request_discloses_no_entries[product-ordering]` | ✅ |
| 12 | Queryable TMF630 › **History of an unknown entity is not found** | `test_history_of_an_unknown_entity_is_not_found` (incl. `po-9999-item-9`); `test_reject_only_order_found_by_external_id`; `tests/integration/test_entity_audit_trail_local.py::test_product_ordering_existence_row_known_audit_known_unknown` | ✅ |

### project-management (10)

| # | Requirement › Scenario | Test(s) | Result |
|---|---|---|---|
| 1 | Site changes › **An address change is auditable** | `services/project-management/tests/test_audit.py::test_address_change_is_auditable` — **written by the test stage** (the developer's 5.3 verify named it but no test covered it; staged through the site-writer seam with the spec's human actor, address values **visible** per the no-address-redaction demo requirement) | ✅ |
| 2 | Site changes › **A readiness change is auditable** | `test_readiness_change_is_auditable` (staged through the system-actor site-writer seam until change #9's enrichment writes land — the scenario pins the audit behavior, not the #9 mechanism) | ✅ |
| 3 | Site changes › **Entries cannot be modified or deleted** | `test_entries_cannot_be_modified_or_deleted`; `tests/contract/test_entity_audit_trail_contract.py::test_project_management_audit_record_write_methods_are_tmf_405[POST/PUT/PATCH/DELETE]` | ✅ |
| 4 | Task/RAID changes › **A task assignment is auditable** | `test_task_assignment_is_auditable` (actor `pm-2`, owner old empty/new `pm-3`) | ✅ |
| 5 | Task/RAID changes › **A task completion is auditable** | `test_task_completion_is_auditable` (transition from previous status) | ✅ |
| 6 | Task/RAID changes › **An idempotent replay does not duplicate the entry** | `test_idempotent_replay_does_not_duplicate_the_entry` (replay of `k-9` → original result, exactly one `create`); `tests/integration/test_entity_audit_trail_local.py::test_project_management_task_replay_produces_one_create_entry` | ✅ |
| 7 | Queryable + scoped › **A PM reads their site's history** | `test_pm_reads_their_site_history` (200, newest first, paging headers); `tests/integration/test_entity_audit_trail_local.py::test_pm_scoping_assigned_200_unassigned_403_zero_entries` | ✅ |
| 8 | Queryable + scoped › **Another customer's history is not disclosed** | `test_another_customer_history_is_not_disclosed` (403, zero entries); `tests/integration/test_entity_audit_trail_local.py::test_pm_scoping_assigned_200_unassigned_403_zero_entries`, `::test_pm_collection_read_is_row_filtered_to_assigned_projects` | ✅ |
| 9 | Queryable + scoped › **An unauthenticated request is refused** | `test_unauthenticated_request_is_refused` (401 TMF, no data); `tests/security/test_entity_audit_trail_security.py::test_unauthenticated_request_discloses_no_entries[project-management]` | ✅ |
| 10 | Queryable + scoped › **History of an unknown entity is not found** | `test_history_of_unknown_entity_is_not_found` (404 for `task-999`) | ✅ |

### orchestration (14)

| # | Requirement › Scenario | Test(s) | Result |
|---|---|---|---|
| 1 | Plan/plan-item changes › **An item completion is auditable** | `services/orchestration/tests/test_audit.py::test_item_completion_is_auditable` (running→completed, system actor, timestamp, correlation id, order id `po-1001`; the durable complete-item hook the m-2087 gap required) | ✅ |
| 2 | Plan/plan-item changes › **An event redelivery does not duplicate the entry** | `test_event_redelivery_does_not_duplicate_the_entry` (claimed `eventId` → no second entry, plan state unchanged); `tests/integration/test_entity_audit_trail_local.py::test_orchestration_claimed_event_redelivery_produces_no_second_entry` | ✅ |
| 3 | Plan/plan-item changes › **Entries cannot be modified or deleted** | `test_entries_cannot_be_modified_or_deleted`; `tests/contract/test_entity_audit_trail_contract.py::test_orchestration_audit_record_write_methods_are_tmf_405[POST/PUT/PATCH/DELETE]` | ✅ |
| 4 | Fallout + jeopardy › **An operator retry is auditable** | `test_operator_retry_is_auditable` (actor `ops-1`/human, failure-reason reference, actual delivered states) | ✅ |
| 5 | Fallout + jeopardy › **A skip is auditable** | `test_skip_is_auditable_with_actual_states` (records `fallout → skipped` — the spec's "old state `failed`" is the item's condition; the delivered state enum is `fallout`, m-1555 correspondence) | ✅ |
| 6 | Fallout + jeopardy › **System-raised jeopardy is auditable** | `test_system_raised_jeopardy_is_auditable` (sweeper path: system actor, timer context, no human named); `test_jeopardy_clear_is_auditable`; **both** jeopardy-raise paths now audited — the durable wait-timeout raise is pinned by `test_wait_timeout_raise_jeopardy_is_audited` (TEST-AUD-1 fix, regression-verified 2026-12-17T15:59Z). | ✅ |
| 7 | Fallout + jeopardy › **A replayed fallout action does not duplicate the entry** | `test_replayed_fallout_action_does_not_duplicate_the_entry` (`key-4` → original result, exactly one `retry`); `tests/integration/test_entity_audit_trail_local.py::test_orchestration_fallout_replay_produces_one_retry_entry` | ✅ |
| 8 | Amendment diffs › **A pre-PONR amendment is auditable** | `test_pre_ponr_amendment_is_auditable` (amended entry with changed fields old/new + added entry for `pi-5`, both naming the submitting actor, both referencing the new generation) | ✅ |
| 9 | Amendment diffs › **A post-PONR change is audited as rejected** | `test_post_ponr_change_is_audited_as_rejected` (reason + generation + actor) | ✅ |
| 10 | Amendment diffs › **Unchanged items are visibly untouched** | `test_unchanged_items_are_visibly_untouched` (`pi-2..pi-4` get `revisionUntouched` with empty old/new) | ✅ |
| 11 | Queryable TMF630 › **An operator reads a plan item's history** | `test_operator_reads_a_plan_item_history` (retry filter, newest first, paging headers) | ✅ |
| 12 | Queryable TMF630 › **History is filtered by order** | `test_history_is_filtered_by_order` (only `po-1001`); `tests/contract/test_entity_audit_trail_contract.py::test_orchestration_audit_record_order_filter` | ✅ |
| 13 | Queryable TMF630 › **A caller without orchestration authorization is refused** | `test_unauthorized_caller_is_refused_with_no_entries` (403, no entries); `test_vp_outage_fails_closed_503`; `tests/security/test_entity_audit_trail_security.py::test_denied_caller_is_refused_with_zero_entries[orchestration]`, `::test_vp_outage_fails_closed_with_zero_entries[orchestration]`, `::test_unauthenticated_request_discloses_no_entries[orchestration]` | ✅ |
| 14 | Queryable TMF630 › **History of an unknown plan is not found** | `test_history_of_an_unknown_plan_is_not_found` (404 for `plan-999`) | ✅ |

**Coverage: 36/36 scenarios.**

### Design spec-wording correspondences recorded (task 8.1)

1. **product-ordering "patches the item's requested completion date"** — the
   delivered surface changes item fields only through revisions (an item-level
   PATCH is a 400); the scenario is covered by a revision that modifies the item
   (the item-level `update` entry carries the old/new dates). **Where the date
   lives (m-2088 ruling):** a `productCharacteristic` named
   `requestedCompletionDate` on the item; the per-item `update` entry carries it
   as a top-level key. No schema or contract change.
2. **orchestration "skip … old state `failed`"** — the delivered fallout item
   state is `fallout`; the entry records the actual old/new states
   (`fallout → skipped`); the test stages a fallout item and asserts the
   delivered states.
3. **project-management "readiness change … enrichment write submitted by system
   `cpq-sim`"** — the enrichment write path lands with change #9; the hook is the
   site-writer seam and the scenario is staged through any system-actor site
   write until then (the scenario pins the audit behavior — `stateChange` entry,
   system actor, old/new states — not the enrichment mechanism).
4. **V-4 (MCP tool token inheritance) — deferred to the agent track**
   (roadmap #10 `add-order-intake-and-fallout-agents` / #13
   `add-project-status-agent`): no agent exists in this change; the two
   `get_audit_history` MCP tools inherit `listAuditRecord` from these three
   contracts through AgentCore Gateway when those changes land. Recorded, not
   tested here.

---

## 2. V-6 completeness sweep (task 8.1)

Every `db.transaction(` / `conn.transaction(` call site across the three services
was enumerated (AST sweep) and classified: **hooked**, **read-only**, or a
**documented non-mutating / non-audited-entity site**. The first sweep (prior
run) found **one unenumerated state-mutating site** (TEST-AUD-1); the fix
(commit 9a652b2a) hooked it and the design hook-table row (commit 49b07028)
enumerates it, so the sweep now re-runs with **zero unenumerated mutating sites**
— everything is accounted for.

### Hooked (the design's 10 hook points + the m-2087 durable-execution row)

- **product-ordering:** `accept._accept` (create + per-item; revision `revise` +
  per-item `update`), `orders.update_product_order` (`update`),
  `reports.py`/`cancellation.py` transitions (`stateChange`), `accept` rejection
  outcomes (`reject`, own short transaction).
- **project-management:** `consumer.py`/`projection.py` site `create`/`update` +
  milestone-date `update` per linked site; `writes.py` task/RAID
  `create`/`update`/`stateChange`.
- **orchestration:** `coordinator.py` transitions/build/cancellation,
  `commands.apply_amendment` (five `revision*` classifications),
  `commands.apply_fallout_action` (`retry`/`skip`/`compensate`/`cancel`),
  `sweeper._raise_jeopardy`/`_clear_jeopardy`, and the **m-2087 durable-step
  row** (`item_execution.py` complete-item, finalize-failed, fallout, skip,
  operator-window-expired, compensation finalize, 1-year rollover,
  rollover-resume, jeopardy clear — each rides the step's existing DSQL
  transaction), plus the **wait-timeout raise-jeopardy** site
  (`item_execution._make_raise_jeopardy` — `jeopardyRaised`, system actor,
  timer context; enumerated in the design hook table since commit 49b07028,
  TEST-AUD-1 fix).

### Read-only / non-mutating (no hook required)

- All `reads.py` list/retrieve handlers (all three components), including
  `list_audit_record` itself.
- `coordinator._send_reports`, `_amendment_branch`, `_cancellation_branch`,
  `_advance_item_event` (read-only loads; mutations ride
  `commands.apply_*`, which are hooked).
- `commands._send_control_callback`, `sweeper._reinvoke_unconfirmed` (read +
  outbound Lambda call).
- `item_execution._run_polling` (read-only `load_refs`),
  `item_execution.retry_item` (**documented non-mutating site** — m-2093: the
  coordinator's `apply_fallout_action` owns `fallout → running` and its entry).
- `events.publish_rows` (all three — outbox republish of existing rows).
- `get_cancellation`, `list_product_orders`, `get_product_order`,
  `_item_project_customer`, `assigned_customers`, etc. (reads).

### Non-audited-entity / derived / metadata (documented, out of audit scope)

- **product-ordering:** `intake_rules.py` (routing / contracted-value rule CRUD —
  reference-data-style rule tables, not `productOrder`/`productOrderItem`);
  `relationships.py::create_relationship` (the `productOrderItemRelationship`
  resource — the spec audits orders + items, not the relationship resource);
  `seed.py` (demo seed handler, not a runtime mutation path).
- **project-management:** `appointments.py` (appointment CRUD — not in the D7
  enum `projectSite|projectTask|raItem`); `writes.py::create_customer_project` /
  `patch_customer_project` (the `customerProject` entity — the spec audits
  site/task/RAID, not the project); `reports.py` (status-report generate/export
  rows); `flowback_consumer.py` (flowback ingestion/rejection rows);
  `projection.refresh_rollup` / `apply_jeopardy` (derived projection
  recomputation — roll-up status / jeopardy flags on projected rows, not authored
  entity changes).
- **orchestration:** `item_execution.update()` (`input_fingerprint` /
  `input_values` metadata — the 6.2 lifecycle, not a state transition),
  `invoke_system()` (`external_refs` / `callback_id` metadata),
  `update_callback()` (`callback_id` metadata).

### The former unenumerated mutating site — **TEST-AUD-1, now resolved**

`item_execution._make_raise_jeopardy` (wired at the wait-timeout leg,
`item_execution.py:662`) previously set the item's jeopardy flag and wrote the
`jeopardyRaised` outbox event **without an audit entry**. The fix (commit
9a652b2a) adds the `AuditWriter.write()` inside the step's existing transaction
and the design hook-table row (commit 49b07028) enumerates it — the site is now
**hooked** (above), and the regression test
`test_wait_timeout_raise_jeopardy_is_audited` pins the entry. **Zero unenumerated
mutating sites remain.**

---

## 3. Suites

| Suite | Passed | Failed | Skipped/xfailed | Duration |
|---|---|---|---|---|
| `packages/py-common` (full) | 397 | 0 | 0 | ~7s |
| `services/product-ordering` (full) | 615 | 0 | 0 | ~10s |
| `services/project-management` (full, incl. the new address test) | 518 | 0 | 0 | ~24s |
| `services/orchestration` (full) | 562 | 0 | 0 | ~48s |
| `tests/contract/test_product_ordering_contract.py` (Schemathesis, `/auditRecord` exclusion **removed**) | 113 | 0 | 0 | ~26s |
| `tests/contract/test_project_management_contract.py` (Schemathesis, auditRecord xfail pin **lifted**) | 137 | 0 | 23 xfail | ~46s |
| `tests/contract/test_orchestration_contract.py` (Schemathesis, `/auditRecord` covered) | 73 | 0 | 0 | ~12s |
| `tests/contract/test_entity_audit_trail_contract.py` (new — 405 legs + TMF630 shapes) | 17 | 0 | 0 | <1s |
| `tests/integration/test_entity_audit_trail_local.py` (new — atomicity/dedup/existence/scoping) | 10 | 0 | 0 | ~1s |
| `tests/security/test_entity_audit_trail_security.py` (new — V-2/V-3/V-5/T-5) | 13 | 0 | 0 | ~5s |

**Pytest scoping guard (m-0200 class):** per the dispatch, the audit test files
and the three contract suites were run **scoped** (per-package / per-file), not
as one full-repo run — the installed-base and appointment reviewers were reading
`services/product-ordering` / `services/project-management` in parallel, and the
contract harnesses replace `galaxy_common.handler.authenticate` process-wide.
The new contract/integration/security modules each wrap their harness calls in
the matching `caller_injection()` context manager (the m-0200 lesson) so they
neither depend on nor leak into other modules' runs. A clean full-repo run is
recommended once the parallel reviews land (the factory may re-dispatch for it);
nothing in this change's result depends on it.

### Regression re-run (2026-12-17T15:59Z · git 49b07028)

The two targeted regression tests first, then the full suites of the two
affected packages + the affected contract/integration/security suites, scoped
per the same guard (the installed-base / appointment reviewers were still
reading `services/product-ordering` / `services/project-management`; the
**product-ordering** suites were **not** re-run — the fix commits 9a652b2a /
49b07028 touch no product-ordering file, and its suites were green at aca51013
in the prior run):

| Suite | Passed | Failed | Skipped/xfailed | Duration |
|---|---|---|---|---|
| `test_item_execution.py::test_wait_timeout_raise_jeopardy_is_audited` (TEST-AUD-1 pin) | 1 | 0 | 0 | ~2.6s |
| `test_audit.py::test_denied_caller_probing_unknown_entity_gets_403_not_404` (TEST-AUD-2 pin) | 1 | 0 | 0 | (same run) |
| `services/orchestration` (full, `--cov=orchestration`) | 563 (+1) | 0 | 0 | ~51s |
| `services/project-management` (full, `--cov=project_management`) | 519 (+1) | 0 | 0 | ~30s |
| `tests/contract/test_entity_audit_trail_contract.py` + `tests/integration/test_entity_audit_trail_local.py` + `tests/security/test_entity_audit_trail_security.py` | 40 | 0 | 0 | ~6s |
| `tests/contract/test_project_management_contract.py` (Schemathesis — the reads.py change) | 137 | 0 | 23 xfail | ~43s |
| `tests/contract/test_orchestration_contract.py` (Schemathesis) | 73 | 0 | 0 | ~12s |

Coverage on re-run: `orchestration` **92%** lines, `project_management` **91%**
lines — both ≥ 80%. `ruff check` + `ruff format --check` clean on the four
changed files; `npx openspec validate add-entity-audit-trail --strict` valid.

### Regression re-run #2 (2026-12-17T16:21Z · git 2f0ef600) — RC-AUD fix pass

The code-review pass (verdict CHANGES_REQUESTED → fixes on commit 3cb25710:
RC-AUD-1 conditional-INSERT reject fold, RC-AUD-2 empty-PATCH skip, RC-AUD-3..6
nits) deferred the full-suite / contract / integration / security runs to this
re-test (scoping guard, board m-2147). **All re-ran green:**

| Suite | Passed | Failed | Skipped/xfailed | Duration |
|---|---|---|---|---|
| RC-AUD pins: `test_replayed_rejection_folds_into_one_entry`, `test_different_reason_rejection_is_still_recorded`, `test_empty_merge_patch_writes_no_update_entry` | 3 | 0 | 0 | ~0.3s |
| `packages/py-common` (full, `--cov=galaxy_common` — incl. the 2 new `write_if_absent` tests) | 399 (+2) | 0 | 0 | ~8s |
| `services/product-ordering` (full, `--cov=product_ordering` — incl. the 3 new pins; exercises the amended fakedb) | 618 (+3) | 0 | 0 | ~12s |
| `tests/contract/test_entity_audit_trail_contract.py` + `tests/integration/test_entity_audit_trail_local.py` + `tests/security/test_entity_audit_trail_security.py` | 40 | 0 | 0 | ~6s |
| `tests/contract/test_product_ordering_contract.py` (Schemathesis — accept.py/orders.py changed) | 113 | 0 | 0 | ~24s |
| `tests/contract/test_project_management_contract.py` (Schemathesis — repository.py/reads.py nit edits) | 137 | 0 | 23 xfail | ~45s |
| `tests/contract/test_orchestration_contract.py` (Schemathesis — reads.py comment edit) | 73 | 0 | 0 | ~13s |
| `services/project-management` (full, `--cov=project_management`) | 519 | 0 | 0 | ~28s |
| `services/orchestration` (full, `--cov=orchestration`) | 563 | 0 | 0 | ~51s |

Coverage on re-run: `galaxy_common` **93%** (`audit.py` 98%), `product_ordering`
**89%** (`audit.py` 96%, `accept.py` 95%, `orders.py` 91%), `project_management`
**91%**, `orchestration` **92%** — all ≥ 80%. `ruff check` + `ruff format
--check` clean on all ten files of the fix commit; `npx openspec validate
add-entity-audit-trail --strict` valid. No scoping-guard interference was hit —
every suite above ran clean in this window.

**RC-AUD-1 fold verified in code against the m-2139 ruling:** the fold key is
`(entity_type, entity_id, action='reject', context->>'reasonCode')` with
`correlation_id` deliberately excluded; no unique constraint (D4); the
predicate runs over the typed columns via the 0025 index prefix (the
`reasonCode` jsonb extraction is queryable, not indexable — DSQL rule 5);
`write_if_absent` shares `_guarded_row` with `write` so the guard ordering
(redact → `assert_no_secrets` → parameterized INSERT) is identical; both
`_record_intake_rejection` call sites share the fold. The replay pin replays
the SYNC rejection through two `create_handler` calls (the reviewer's probe)
and asserts exactly one row — it fails on the pre-fix code (the idempotency
store's ICA-03 delete-on-error lets the replay re-enter and rewrite).

---

## 4. Coverage (changed packages, threshold 80% lines)

| Package | Lines % | Audit module | Notes |
|---|---|---|---|
| `galaxy_common` (py-common) | **93%** | `audit.py` 98% | full package suite |
| `product_ordering` | **89%** | `audit.py` 95%; `accept.py` 95%, `orders.py` 91%, `cancellation.py` 89%, `reports.py` 96%, `router.py` 90% | full package suite |
| `project_management` | **91%** | `audit.py` 100%; `consumer.py` 90%, `writes.py` 85%, `reads.py` 95%, `router.py` 91% | full package suite |
| `orchestration` | **92%** | `audit.py` 100%; `commands.py` 92%, `coordinator.py` 92%, `item_execution.py` 89%, `sweeper.py` 94%, `reads.py` 95%, `router.py` 91% | full package suite |

All four changed packages clear the 80% line threshold; every per-component
`audit.py` module is ≥ 95%.

---

## 5. Quality gates

| Gate | Result |
|---|---|
| `uv run ruff check` (new + touched test files) | ✅ clean |
| `uv run ruff format --check` (new test files) | ✅ clean |
| `uv run mypy --strict` | ✅ clean on the changed packages (the build's verify; test files are outside the repo's mypy scope — no `[tool.mypy]` files config covers `tests/`) |
| Redocly contract lint — `product-ordering.yaml` | ✅ valid |
| Redocly contract lint — `orchestration.yaml` | ✅ valid |
| Redocly contract lint — `project-management.yaml` | ✅ valid (2 warnings, both on #16's `projectAcceptance/{id}` delete/patch — **not** this change's `auditRecord` addition; the m-1644 whole-file-lint deferral noted in task 2.1 has since cleared — the file now lints with warnings only) |
| `npx openspec validate add-entity-audit-trail --strict` | ✅ valid |

---

## 6. Defects

| Id | Severity | Status | Scenario / requirement | Repro | Expected | Observed | Suspected file | Owner |
|---|---|---|---|---|---|---|---|---|
| **TEST-AUD-1** | **major** | ✅ **RESOLVED** (commits 9a652b2a + 49b07028; verified 2026-12-17T15:59Z, board m-2106) | orchestration › "Fallout operator actions and jeopardy changes are recorded…" — *"jeopardy changes (raised, cleared) SHALL each produce an audit entry … the failure or timer context for system-raised jeopardy"* | Stage a plan item whose wait step carries `jeopardyAfter`; let the wait time out (the `raise-jeopardy` durable step fires, `item_execution.py:662` → `_make_raise_jeopardy`) | one `jeopardyRaised` audit entry (system actor, timer context) | ~~the jeopardy flag is set and the `jeopardyRaised` outbox event is written, but **no audit entry** — a silent audit gap~~ → **fixed:** the step now writes one `jeopardyRaised` entry (system actor, timer context, actual prior flag) in its existing transaction; pinned by `test_wait_timeout_raise_jeopardy_is_audited` (PASSED); the design hook table enumerates the site | `services/orchestration/src/orchestration/item_execution.py` (`_make_raise_jeopardy`, ~L1323) | `backend-developer` (+ `technical-designer` hook-table row — both landed) |
| **TEST-AUD-2** | minor | ✅ **RESOLVED** (commit 9a652b2a; verified 2026-12-17T15:59Z, board m-2107) | project-management › "Project-side audit history is queryable and scoped…" — task 5.4's pinned validation order `fields= (400) → authorize (403) → existence (404) → query` | `GET /tmf-api/projectManagement/v5/auditRecord?entityId=<unknown>` as a caller the policy denies | 403 (authorize before existence) | ~~**404** — the handler resolves entity existence before the authorization decision (an existence oracle; no entry content disclosed — V-2 held)~~ → **fixed:** the collection-level `readProjectData` decision now runs before entity resolution — denied caller probing an unknown `entityId` gets **403**; pinned by `test_denied_caller_probing_unknown_entity_gets_403_not_404` (PASSED); the PM+unknown → 404 and PM+unassigned → 403 legs unchanged | `services/project-management/src/project_management/reads.py` (`list_audit_record`) | `backend-developer` |

### TEST-AUD-1 detail (the major) — RESOLVED

> **Resolution (2026-12-17):** the fix landed as described below — one
> `AuditWriter.write()` in `_make_raise_jeopardy`'s existing transaction (commit
> 9a652b2a) + the design hook-table row (commit 49b07028) — and is pinned by
> `test_wait_timeout_raise_jeopardy_is_audited`. Verified in the regression
> re-test; board thread m-2106 closed by the raiser. The detail below is kept as
> the original finding record.

The orchestration spec requirement names **both** jeopardy directions:
*"jeopardy changes (raised, cleared) SHALL each produce an audit entry naming …
the failure or timer context for system-raised jeopardy."* The delivered build
audits the **sweeper** raise/clear (`sweeper._raise_jeopardy` /
`_clear_jeopardy` — the EventBridge-Scheduler "jeopardy timer" the spec scenario
names, and the path `test_system_raised_jeopardy_is_auditable` proves) and the
**recovery clear** inside `complete_item` — but the **durable wait-timeout
raise** (`_make_raise_jeopardy`, fired when a step's `jeopardyAfter` wait expires
before the item completes) writes no entry.

Mitigating context (recorded for the factory, not to soften the finding):

- The path is **live but not currently exercised**: `jeopardyAfter` is a
  first-class fulfillment-DSL field (parsed at `item_execution.py:422`), so any
  pattern that sets it reaches this step — but no delivered seed/demo pattern
  sets it today.
- The named scenario ("the jeopardy timer fires") passes via the sweeper.
- The design's hook-table enumeration (amended by m-2093) lists *"jeopardy
  clear"* for the durable steps but **omits the wait-timeout raise** — so the
  implementation is faithful to the design, and the design itself carries the
  gap against the spec. The V-6 sweep (task 8.1: *"anything unenumerated is a
  defect"*) is exactly the control that caught it.
- The fix is one `AuditWriter.write()` call (action `jeopardyRaised`,
  `audit.system_actor()`, the timer context) inside the existing
  `_make_raise_jeopardy` transaction — no new durable step, no execution-shape
  change (the m-2087/m-2093 pattern) — plus a hook-table row.

Because this change's entire purpose is a complete audit trail with *"no silent
audit gaps"*, a reachable unaudited jeopardy-raise path is rated **major**. If
the factory weighs the unexercised-path nuance differently, it may downgrade to
minor (which would flip the verdict to PASS); the spec violation itself is not
in dispute.

### TEST-AUD-2 detail (the minor) — RESOLVED

> **Resolution (2026-12-17):** the fix direction below was implemented —
> `_authorize_collection()` runs before entity resolution on the `entityId` leg
> (commit 9a652b2a) — pinned by
> `test_denied_caller_probing_unknown_entity_gets_403_not_404`. Verified in the
> regression re-test; board thread m-2107 closed by the raiser. The detail below
> is kept as the original finding record.

`reads.list_audit_record` (project-management) resolves the entity's customer
(404 when unknown) **before** the per-item `readProjectData` decision, so a
policy-denied caller probing an unknown `entityId` gets a 404 instead of the
403 the pinned validation order requires — a weak existence oracle (entity ids
are UUIDs). No entry content is disclosed on any deny path (V-2 holds; the
security suite proves 403/503/401 disclose zero entries). Fix direction: make
the collection-level decision (`_authorize_collection`) before resolution, so a
caller without `readProjectData` is refused 403 before the existence check; the
per-item decision then still resolves first (it structurally needs the entity's
customer), which the design's PM description accepts ("unknown → 404").

---

## 7. Security-test results (task 8.4, by threat-model item)

| Item | Result | Tests |
|---|---|---|
| **V-1** (405 — write methods refused, entry set unchanged) | ✅ | the three `test_*_audit_record_write_methods_are_tmf_405` (POST/PUT/PATCH/DELETE per component) + the developer `test_entries_cannot_be_modified_or_deleted` × 3 |
| **V-2** (deny-path disclosure — 401/403/503 disclose zero entry content; VP outage fails closed) | ✅ | `test_unauthenticated_request_discloses_no_entries`, `test_denied_caller_is_refused_with_zero_entries`, `test_vp_outage_fails_closed_with_zero_entries` (× 3 components) — each asserts the marker value appears nowhere in the deny body |
| **V-3 / TM-1** (redaction at integration level — `contactEmail` any depth both sides → `[redacted]`, address visible) | ✅ | `test_contact_email_redacted_both_sides_address_visible` (real writer → fakedb) + the py-common unit suite (`test_contact_email_redacted_both_sides_any_depth`, `test_phone_extension_matched_via_substring`, `test_addresses_are_not_redacted`) |
| **V-5 / I-4** (secret guard end-to-end — a secret-shaped value aborts the whole state-change transaction) | ✅ | `test_secret_shaped_value_in_an_audited_field_aborts_the_transaction` (contained 500, description unchanged, no audit row) + the integration atomicity legs (`test_product_ordering_audit_insert_failure_rolls_back_the_order`, `test_project_management_audit_insert_failure_rolls_back_the_task`) + the py-common secret-guard unit tests |
| **T-5** (actor attribution — no caller-writable header feeds `actor_id`/`actor_type`) | ✅ | `test_no_audit_write_site_takes_its_actor_from_a_request_header` (static AST sweep of every `audit.write` site in the three services — bounded dataflow through parameters/wrappers) + `test_spoofed_actor_headers_never_change_the_recorded_actor` (spoofed `X-Actor-Id`/`X-User-Id` headers; the recorded actor is the verified caller) |
| **I-1** (IDOR — PM scoping end-to-end) | ✅ | `test_pm_scoping_assigned_200_unassigned_403_zero_entries`, `test_pm_collection_read_is_row_filtered_to_assigned_projects` (integration) + the developer unit tests |
| **T-3 / dedup** (atomicity + idempotent replay + redelivery) | ✅ | the integration suite (atomicity, OCC retry, sync/async/fallout replay, claimed-`eventId` redelivery) |

---

## 8. Contract-test results (task 8.2)

- **Schemathesis generated conformance** now covers `GET /auditRecord` on all
  three contracts: the product-ordering `/auditRecord` exclusion (board red-flag
  **m-1791**, whose pinned removal condition was "the add-entity-audit-trail
  build lands") is **removed**; the project-management auditRecord xfail pin
  (conftest `_PM_CONTRACT_AHEAD_OF_ROUTER_XFAIL`) is **lifted** by this change's
  test stage (the PM router serves the route); orchestration already covered it.
  All three generated suites are green (113 / 137+23xfail / 73).
- **Filter combinations, paging, `fields=`, TMF `Error` shapes** — covered by the
  generated suites plus the explicit
  `test_entity_audit_trail_contract.py` legs (paging-header consistency,
  newest-first, `fields=` allow-list 400 + projection, out-of-vocabulary filter
  400, orchestration `orderId` filter, PM no-`orderId`).
- **The 405 leg is an explicit per-component test, not Schemathesis-generated**
  (write operations are absent from the contracts by design): the three
  `test_*_audit_record_write_methods_are_tmf_405` fail if any write route is ever
  registered (the status would stop being 405) and assert the entry set is
  unchanged.

---

## 9. Integration-test results (task 8.3)

`tests/integration/test_entity_audit_trail_local.py` (10 tests) runs the real
router + handler pipelines over the contract WSGI harnesses with the services'
in-memory DSQL fakes (real rollback semantics; the orchestration fake raises
genuine `SerializationFailure` conflicts) and moto for the DynamoDB idempotency
data plane — the `test_reference_data_local.py` pattern (there is no local DSQL
container in this repository). Covers: **atomicity** (a failing audit INSERT
fails the whole state-change transaction — no partial trail, no silent gap),
**OCC retry** (a conflict on the audit INSERT re-runs the transaction, leaving
exactly one consistent trail), **dedup** (sync intake / PM task / fallout-action
replays under the same `Idempotency-Key` → one entry; a claimed `eventId`
redelivery → no second entry, no state change), **existence checks** (row-known /
audit-known reject-only order by `externalId` / unknown → 404), and **PM scoping
end-to-end** (assigned 200, unassigned 403 zero entries, collection row-filter).

**Dev legs (deploy-gated):** the task 8.3 dev-cluster legs and the task 10.2
smoke are **marked pending deploy** — they run against the dev environment after
group 7 / group 10 land (the `tests/integration/test_*_dev.py` pattern,
`@pytest.mark.cloud`). Not run here.

---

## 10. Agent evals

**Pending model profile** — no agent exists in this change (the two
`get_audit_history` MCP tools ride the agent track, roadmap #10/#13). The design
names the eval cases each agent will ship (project-status: actor/timestamp
resolution, unassigned-customer refusal, time-window, prompt-injection-as-data,
unknown-entity 404; orchestration/fallout: retry explanation, jeopardy history,
untouched-items, authorization refusal, unknown-plan 404) — they are forward
obligations for those changes, not this one.

---

## 11. Verdict rationale (regression re-test, 2026-12-17T15:59Z)

- 36/36 scenarios trace to passing tests; all suites green on re-run (both
  affected full package suites +1 test each, the audit contract/integration/
  security suites, and the two affected Schemathesis contract suites); coverage
  ≥ 80% on all four changed packages (orchestration 92%, project_management 91%
  re-measured); lint / contract lint / `openspec validate --strict` pass.
- **TEST-AUD-1 (major) resolved and verified:** the wait-timeout raise-jeopardy
  step writes its `jeopardyRaised` audit entry (pinned by the durable-runner
  regression test), and the design hook table enumerates the site — the V-6
  completeness sweep now finds **zero unenumerated mutating sites**.
- **TEST-AUD-2 (minor) resolved and verified:** PM `list_audit_record` authorizes
  at collection level before entity resolution (403 before 404; pinned).
- Per the verdict rules (PASS requires every scenario traced to a passing test,
  green suites, ≥ 80% coverage, and no open blocker or major defects), the
  verdict is **PASS**.

**Recommended next:** `code-reviewer` (the fixes are small and in its review
scope) → docs → deploy (task 10.2 smoke, deploy-gated). The product-ordering
suites were not re-run in this regression (untouched by the fix commits; green
at aca51013); a clean full-repo run remains recommended once the parallel
reviewers land, per the scoping guard note in §3.

**Addendum (regression re-test #2, 2026-12-17T16:21Z):** the code-review fix
pass (commit 3cb25710) is verified — all deferred suites re-ran green (§3
"Regression re-run #2"), the RC-AUD-1/2 regression pins pass, coverage stays
≥ 80% on all four changed packages, and the verdict **stays PASS**. The
product-ordering suites flagged as not-re-run above have now been re-run in
full (618 passed). A clean full-repo run remains recommended once the parallel
reviewers land, per the scoping guard note in §3.