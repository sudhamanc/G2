# Test report: allow-retired-versions-for-lifecycle-orders

Verdict: **PASS** (test stage; cloud e2e legs deploy-gated per the delivered dev-suite precedent)
Run: 2026-12-16 (UTC) · git 320b4b22 + parallel-wave commits (d815fcf6, a4d3ed4b) + uncommitted test-stage files (factory commits after the test gate)

Change under test: action-aware retired-version acceptance — `validate_item_version`
gains the required `action` kwarg; `retired` versions are accepted for
`modify`/`delete` lifecycle items and rejected for `add`/`noChange` new-sales
items with the pinned TMF 400 message; `draft`/`test` rejections stay
byte-identical. Product code committed at 6e352eba (build PASS: 567/206/238).
This stage wrote/independently verified tests only — **no production code was
modified**.

## Traceability

Matrix per design.md › Test design hooks §12 (PO-1…PO-12 + PC-1). Every
scenario has at least one passing automated test at the level the matrix pins.
"dev e2e" = `tests/integration/test_retired_versions_dev.py` (cloud-marked,
gated on `GALAXY_RUN_CLOUD_TESTS=1` + the group-5 deploy — see Suites).

| # | Spec scenario | Test(s) | Result |
|---|---|---|---|
| PO-1 | Order citing an unknown catalog version is rejected | unit: `test_product_ordering_domain.py::test_version_string_mismatch_is_400` · accept: `test_accept.py::test_unknown_version_is_400_naming_the_item` · contract: `test_product_ordering_contract.py::test_product_ordering__unknown_catalog_version__400_naming_item_nothing_stored` | PASS |
| PO-2 | Invalid characteristic rejects the whole order | accept: `test_accept.py::test_bad_characteristic_is_400_naming_item_and_reason` · contract: `test_product_ordering_contract.py::test_product_ordering__invalid_characteristic__400_whole_order_rejected` | PASS |
| PO-3 | Order citing a non-active version is rejected | unit: `test_product_ordering_domain.py::test_non_active_version_is_400_naming_the_state`, `::test_draft_and_test_versions_reject_every_action_byte_identically` · accept: `test_accept.py::test_draft_version_is_400_naming_the_state` · contract: `::test_product_ordering__non_active_version__400_naming_state_nothing_stored`, `::test_product_ordering__non_active_version__400_body_matches_contract_example_byte_for_byte` (the `nonActiveVersion` example pins the message byte-for-byte) | PASS |
| PO-4 | A disconnect order citing a retired version is accepted | unit: `test_product_ordering_domain.py::test_retired_version_passes_lifecycle_actions[delete]` · accept: `test_accept.py::test_delete_item_citing_retired_version_is_accepted` (201 acknowledged + usage row + exactly one outbox `ProductOrderCreateEvent`) · contract: `::test_product_ordering__retired_disconnect__201_acknowledged_one_create_event` · dev e2e: `test_retired_versions_dev.py::test_retired_versions_dev__po4__retired_disconnect_accepted_201_one_create_event` | PASS |
| PO-5 | A change order citing a retired version is accepted | unit: `…::test_retired_version_passes_lifecycle_actions[modify]` · accept: `test_accept.py::test_modify_item_citing_retired_version_is_accepted_and_retrievable` · dev e2e: `…::test_retired_versions_dev__po5__retired_change_accepted_retired_reference_retrievable` | PASS |
| PO-6 | A new-sales order citing a retired version is rejected with a reason | unit: `test_product_ordering_domain.py::test_retired_version_rejects_new_sales_actions_with_the_reason[add]` (stable substrings + exact render == the contract's `retiredNewSalesVersion` example) · contract: `::test_product_ordering__retired_new_sales_version__400_body_matches_contract_example` (400 `InvalidInput`, body == example, nothing stored) · accept: `test_accept.py::test_new_sales_item_citing_retired_version_is_400_nothing_stored` · dev e2e: `…::test_retired_versions_dev__po6__retired_new_sales_rejected_400_nothing_stored` | PASS |
| PO-7 | A no-change item citing a retired version is rejected | unit: `…::test_retired_version_rejects_new_sales_actions_with_the_reason[noChange]` · accept: `test_accept.py::test_nochange_item_citing_retired_version_is_rejected` · contract: `::test_product_ordering__retired_new_sales_nochange_mismatch__all_400_nothing_stored` | PASS |
| PO-8 | One offending item rejects the whole order | accept: `test_accept.py::test_one_offending_item_rejects_the_whole_order_no_partial_order` (item[0] modify-retired ∥ item[1] add-retired → 400 naming `productOrderItem[1]`; zero order/usage/outbox rows) | PASS |
| PO-9 | Characteristics of a retired version are still validated | accept: `test_accept.py::test_characteristics_of_retired_version_are_still_validated` (bandwidthMbps 5000 > 1000 → 400 naming item + characteristic) · dev e2e constraint shape: `test_retired_versions_dev.py::test_retired_versions_dev__pc1__retired_demo_spec_readable_with_state_exposed` (10–1000 exposed on the retired read) | PASS |
| PO-10 | A revision modifying an item onto a retired version is accepted | accept: `test_accept.py::test_revision_modify_onto_retired_version_is_accepted` (201, references the original, original unchanged apart from the relationship) · dev e2e: `…::test_retired_versions_dev__po10__revision_modify_onto_retired_accepted_original_unchanged` | PASS |
| PO-11 | A revision adding a new-sale item onto a retired version is rejected | accept: `test_accept.py::test_revision_add_onto_retired_version_is_rejected_original_untouched` (400 naming item + state; original untouched) · dev e2e: `…::test_retired_versions_dev__po11__revision_add_onto_retired_rejected_original_untouched` | PASS |
| PO-12 | Asynchronous intake applies the same rule | consumer: `test_consumer.py::test_async_new_sales_on_retired_version_is_permanent_rejection` (permanent 400 via the delivered `domain.is_permanent` path — `outcome=rejected-permanent` log + existing metric dimension, acked, no redelivery, DLQ untouched, no order), `::test_async_identical_resubmission_after_rejection_is_deterministic` (same key/externalId → same 400 body, no order) · dev e2e: `…::test_retired_versions_dev__po12__async_new_sales_permanent_rejection_no_order` (SQS leg + consumer CloudWatch `rejected-permanent` log + deterministic re-send) | PASS |
| PC-1 | A retired version remains readable with its state exposed | **pinning regression (D3):** `services/product-catalog/tests/test_pc1_retired_version_readable.py::test_pc1__retired_version_remains_readable_with_its_state_exposed` (delivered PATCH transitions → GET auth-only as a different principal: 200, full stored content unchanged, `lifecycleStatus` `retired`, no Cedar call), `::test_pc1__seeded_lifecycle_demo_spec_retires_and_stays_readable` (the seeded `ee2ff0aa-…` fixture), `::test_pc1__retired_demo_spec_re_run_transition_is_409_state_unchanged` (the runbook's re-run skip) · dev e2e: `…::test_retired_versions_dev__pc1__retired_demo_spec_readable_with_state_exposed` | PASS |

Supporting (task 3.1) contract legs:
- CPQ twelve-name enum: `test_cpq_simulator_contract.py::test_cpq_simulator__scenario_catalog__lists_the_twelve_seeded_scripts` (`GET /scenarios` = the code's closed set, the five `retired-*` descriptors carry the LLD §6.3 flags), `::test_cpq_simulator__scenario_selection__all_twelve_names_accepted` (PUT /scenario + PUT /config accept all twelve, reject the thirteenth), `::test_cpq_simulator__contract_scenario_enums__in_sync_with_the_code` (all six contract enum places == `SCENARIO_NAMES`).
- Seed legs (group 2, re-verified green): `test_product_catalog_seed.py` lifecycle-demo legs; `simulators/cpq/tests` twelve-name/seed legs.

**m-1539 D5 verification (rollback re-activation):** the rule keys on the
version's *current* `lifecycle_status` at validation time — there is no
transition-history check anywhere in the accept path — so a version that
re-enters `active` via a promotion rollback passes any action exactly like a
normally-promoted one. Pinned by the `active`×4-passes row of the domain
matrix (`test_active_version_passes_any_action`). No code change needed.

## Suites

| Suite | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|
| `services/product-ordering/tests` (`uv run pytest`, per-package) | 567 | 0 | 0 | ~37 s |
| `services/product-catalog/tests` | 209 (211 after the parallel #22 wave added 2) | 0 | 0 | ~6 s |
| `simulators/cpq/tests` | 238 | 0 | 0 | ~58 s |
| `tests/contract/test_product_ordering_contract.py` + `test_cpq_simulator_contract.py` (`uv run --with schemathesis pytest`) | 132 | 0 | 0 | ~246 s |
| `tests/integration/test_retired_versions_dev.py` (default) | 0 | 0 | 7 (cloud gate verified) | <1 s |

The three package suites run **per-package** as the tasks pin them (a combined
single-process run hits the pre-existing cross-package conftest name
collision, m-1645 — verified identical on clean HEAD).

**Cloud e2e legs (3.3):** `tests/integration/test_retired_versions_dev.py`
implements the full LLD §6.4 sequence (retire → disconnect + one
`ProductOrderCreateEvent` outbox row published → change → new-sales 400 →
revision pair → async permanent rejection + deterministic re-send) plus the
PC-1 read. Marked `@pytest.mark.cloud`, skipped by default (gate verified:
7 skipped); with `GALAXY_RUN_CLOUD_TESTS=1` it skips cleanly until the
group-5 deploy lands (the lifecycle-demo seed spec 404s → documented skip)
and needs `aws login --profile aws-toolkit` for the Secrets Manager reads —
the same gating as every delivered dev suite. Run after task 5.1:
`GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_retired_versions_dev.py -q`.

## Coverage

| Package | Lines % | Notes |
|---|---|---|
| `product_ordering` | **90%** (2504 stmts, 257 miss) | ≥80% ✓; `domain.py`/`accept.py` (the changed files) fully exercised incl. error paths |
| `product_catalog` | **96%** (738 stmts, 29 miss) | ≥80% ✓; includes the 3 new PC-1 tests |
| `cpq_simulator` | **95%** (1299 stmts, 60 miss) | ≥80% ✓ |

Measured with `uv run pytest <pkg>/tests -q --cov=<package>` at the run above
(the parallel #22 wave's later product-catalog additions were not in this
measurement; their own gate re-measures).

## Lint / types / contracts / specs

- **ruff** `check` + `format --check`: clean on all five files this stage
  touched (`tests/contract/product_ordering_wsgi.py`,
  `tests/contract/test_product_ordering_contract.py`,
  `tests/contract/test_cpq_simulator_contract.py`,
  `tests/integration/test_retired_versions_dev.py`,
  `services/product-catalog/tests/test_pc1_retired_version_readable.py`).
- **mypy --strict**: `src` clean for all three changed packages (21/11/10
  files, zero issues). Package-wide (incl. tests) the remaining errors are
  the pre-existing baseline — 75 (product-ordering), 8 (cpq), 4
  (product-catalog), all **below** the build-time baselines (78/15/7) and
  **none in any file this stage touched**; the two new root-level test files
  carry only the `import-untyped` boto3/`product_catalog` note — the same
  baseline class as the delivered dev suites.
- **Redocly lint** (`npx --yes @redocly/cli lint`): `product-ordering.yaml`
  ✅ clean; `simulators/cpq.yaml` ✅ clean; `product-catalog.yaml` — this
  change's single `info.description` sentence is **lint-clean in isolation
  against HEAD** (verified: HEAD + the sentence → valid 🎉) and coexists with
  #22's in-flight edits (shared-checkout note, m-1468). The shared working
  tree's file currently carries **4 unresolved-refs errors, all inside
  add-reference-data-management (#22)'s in-flight `/promotionRequest` +
  audit blocks** — zero from this change (board red-flag posted; the #16
  `/document*` precedent class).
- **`npx openspec validate allow-retired-versions-for-lifecycle-orders --strict`**: ✅ valid.

## Defects

| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Owner |
|---|---|---|---|---|---|---|---|
| none open for this change | — | — | — | — | — | — | — |

Stage notes (no defect owed by this change):

1. **Pre-existing stale contract test — fixed in-stage (test-only).**
   `test_cpq_simulator_contract.py::test_cpq_simulator__agreement_surface__seeded_read_with_contracted_values`
   asserted the agreement item's spec id `"ps-1"`, stale since commit
   17f389ce switched the seeded agreement to the deterministic UUID
   `2649e528-…` (the test predates that commit and was never re-pinned).
   Re-pinned against `cpq_simulator.seed.AGREEMENT_DEMO_PRODUCT_SPEC_ID`
   (keep-in-sync). Test code only; no production behaviour changed.
2. **Shared-checkout `/auditRecord` exclusion (pinned, with reason).**
   `product-ordering.yaml` carries add-entity-audit-trail's in-flight
   `/auditRecord` path (uncommitted; product code not landed), so the
   generated Schemathesis suite failed ST203/ST103 on it (the router
   correctly answers a TMF 404 for an undeclared route). Excluded from the
   generated suite with a comment pinning the reason and the removal
   condition (when the audit-trail build lands); board red-flag posted.
3. **Shared-checkout `product-catalog.yaml` lint errors (#22).** 4
   unresolved-refs errors inside #22's in-flight blocks; this change's edit
   is isolated-lint-clean (above). Board red-flag posted for the factory /
   #22 owner.

## Agent evals

Not applicable — the change touches no agent, MCP tool, UI screen or durable
workflow (design.md §§4, 7, 8); no UI e2e, durable-workflow or agent-eval
work in this change (task 3.4 scope note).