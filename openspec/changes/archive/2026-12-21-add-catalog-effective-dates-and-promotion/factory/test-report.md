# Test report: add-catalog-effective-dates-and-promotion

Verdict: **PASS** — all five TEST-CAT defects + the m-2423 env-context fix are
verified fixed, both contract suites green, per-package suites green, coverage ≥ 80%, 82/82
scenarios traced, and **task 10.5 (DSQL subset cloud check) PASSED**: the fixed migration SQL
(53770eb3) was replayed byte-identical through the actual deploy runners on the dev DSQL
cluster — 8/8 green (› Cloud check). The re-deploy is unblocked.
Run: 2026-12-21 (task-10.5 gate) · git `2e130ff6` · agent: test-engineer

**Re-test of the local regression.** The five defects raised in the first pass (TEST-CAT-1…5)
were fixed by backend-developer (c6e54be0, b3992656, cac86039) and the env-context gap (m-2423)
in 8c49ca53; both xfail-strict pins were lifted (cac86039). This re-run verifies the fixes are
green and the lifted pins hold. The first-pass report (verdict FAIL, git `6d566f05`) is
superseded by this one; its defect detail is retained in §Defects (now marked FIXED) for the
audit trail.

## Traceability (82 scenarios: 45 product-catalog + 37 service-catalog)

Result key: ✅ passing test · ⛔ blocked by a defect (no passing test until fixed) ·
🔶 unit-pinned, deployed-listener leg pending the task-12 deploy.

### product-catalog (45)

| # | Scenario | Test(s) | Result |
|---|---|---|---|
| 1 | Effective dates are set at creation and readable | test_effective_dates_environments.py::test_effective_dates_set_at_creation_and_readable | ✅ |
| 2 | A contradictory effective window is rejected | test_effective_dates_environments.py::test_contradictory_effective_window_rejected_400 · contract::test_product_catalog__effective_window__contradictory_400 | ✅ |
| 3 | Effective dates cannot change once the version is active | test_effective_dates_environments.py::test_effective_dates_cannot_change_once_active | ✅ |
| 4 | Effective dates are editable while the version is a draft | test_effective_dates_environments.py::test_effective_dates_editable_while_draft | ✅ |
| 5 | Activation before validFrom is refused | test_effective_dates_environments.py::test_activation_before_valid_from_refused_409 | ✅ |
| 6 | Activation after validFrom succeeds | test_effective_dates_environments.py::test_activation_after_valid_from_succeeds | ✅ |
| 7 | An expired active version is retired by maintenance | test_sweep.py::test_expired_active_version_is_retired_with_one_event | ✅ |
| 8 | Expiry maintenance ignores non-active versions | test_sweep.py::test_non_expired_and_non_active_versions_untouched | ✅ |
| 9 | An in-flight order keeps the version content it started with | test_sweep.py::test_retirement_does_not_alter_content | ✅ |
| 10 | A created version defaults to dev | test_effective_dates_environments.py::test_created_version_defaults_to_dev | ✅ |
| 11 | Direct authoring in prod is forbidden | test_effective_dates_environments.py::test_direct_authoring_in_prod_is_forbidden_403 | ✅ |
| 12 | Direct edits of a promoted version are forbidden | test_effective_dates_environments.py::test_direct_edits_of_a_promoted_version_are_forbidden_403 | ✅ |
| 13 | The collection is filterable by environment | test_effective_dates_environments.py::test_collection_filterable_by_environment | ✅ |
| 14 | A promotion request is created and pending | test_promotions.py::test_create_promotion_request_succeeds | ✅ |
| 15 | Skipping an environment is rejected | test_promotions.py::test_create_non_next_environment_returns_400 · contract::test_product_catalog__promotion_create__skip_environment_400 | ✅ |
| 16 | An unknown source version returns 404 | test_promotions.py::test_create_unknown_source_returns_404 | ✅ |
| 17 | Re-submission with the same idempotency key returns the original result | test_promotions.py::test_create_idempotency_replay_returns_original · contract::test_product_catalog__promotion_create__replay_returns_original_result | ✅ |
| 18 | A second pending request for the same family is refused | test_promotions.py::test_create_pending_exists_returns_409 · test_sc_promotion_concurrency.py::test_ct_p1_two_concurrent_creations_exactly_one_request (concurrent pin) | ✅ |
| 19 | The requester cancels a pending request | test_promotions.py::test_cancel_by_requester_succeeds | ✅ |
| 20 | A caller without the role cannot raise a promotion | test_promotions.py::test_create_cedar_deny_returns_403 | ✅ |
| 21 | A platform admin approves | test_promotions.py::test_approve_applies_promotion_atomically | ✅ |
| 22 | A caller without the approver role is forbidden | test_promotions.py::test_approve_non_admin_returns_403 · test_pc_promotion_hardening.py::test_rejected_approval_attempt_publishes_nothing | ✅ |
| 23 | Self-approval is refused | test_promotions.py::test_approve_self_approval_returns_409 | ✅ |
| 24 | An approver rejects with a reason | test_promotions.py::test_reject_succeeds | ✅ |
| 25 | Approval is blocked while validFrom is in the future | test_pc_promotion_hardening.py::test_approve_blocked_while_valid_from_future_returns_409_not_yet_effective | ✅ |
| 26 | Creation on a non-active source is refused | test_promotions.py::test_create_non_active_source_returns_409 | ✅ |
| 27 | Approval re-checks that the source is still active | test_promotions.py::test_approve_source_not_active_returns_409 | ✅ |
| 28 | Approval of a source whose validTo has passed is refused | test_promotions.py::test_approve_source_expired_returns_409 | ✅ |
| 29 | Approval publishes the promotion event | test_pc_promotion_hardening.py::test_event_approval_publishes_promoted_envelope_with_invariants | ✅ |
| 30 | A registered listener receives the promotion event | test_pc_promotion_hardening.py::test_event_approval_publishes_promoted_envelope_with_invariants (unit) | 🔶 |
| 31 | A rejected approval attempt publishes nothing | test_pc_promotion_hardening.py::test_rejected_approval_attempt_publishes_nothing | ✅ |
| 32 | Approval promotes the configuration into test | test_promotions.py::test_approve_applies_promotion_atomically | ✅ |
| 33 | The previously active version in the target environment is retired | test_promotions.py::test_approve_retires_predecessor_as_rollback_point · test_pc_promotion_hardening.py::test_event_apply_emits_applied_active_and_predecessor_retired | ✅ |
| 34 | A future validFrom blocks application | test_pc_promotion_hardening.py::test_approve_blocked_while_valid_from_future_returns_409_not_yet_effective | ✅ |
| 35 | Rollback restores the previous version | test_promotions.py::test_rollback_succeeds_swaps_versions | ✅ |
| 36 | Rolling back a first promotion leaves no active version | test_promotions.py::test_rollback_first_promotion_leaves_no_active | ✅ |
| 37 | An older promotion cannot be rolled back out of order | test_promotions.py::test_rollback_not_most_recent_returns_409 | ✅ |
| 38 | A promotion cannot be rolled back twice | test_promotions.py::test_rollback_already_rolled_back_returns_409 | ✅ |
| 39 | Rollback without a reason is rejected | test_promotions.py::test_rollback_without_reason_returns_400 | ✅ |
| 40 | An update is audited with prior and new values | test_audit_trail.py::test_update_is_audited_with_prior_new_values_correlation_and_environment | ✅ |
| 41 | A promotion approval is audited | test_pc_promotion_hardening.py::test_promotion_approval_is_audited | ✅ |
| 42 | A rejected transition writes no audit record | test_audit_trail.py::test_rejected_transition_writes_no_audit_record | ✅ |
| 43 | The audit trail is filterable and paginated | test_audit_records.py::test_list_audit_records_filters_paging_headers · contract::test_product_catalog__audit_record__filters_paging_and_fields | ✅ |
| 44 | Audit records cannot be modified | test_audit_records.py::test_write_methods_on_audit_collection_return_405 · contract::test_product_catalog__audit_record__write_methods_refused_405 | ✅ |
| 45 | Unauthenticated audit reads are rejected | test_audit_records.py::test_unauthenticated_audit_read_returns_401 · contract::test_product_catalog__promotion_and_audit__unauthenticated_401 | ✅ |

### service-catalog (37)

| # | Scenario | Test(s) | Result |
|---|---|---|---|
| 1 | Effective dates are set at creation and readable | test_sc_effective_dates_hardening.py::test_sc_effective_dates_set_at_creation_and_readable | ✅ |
| 2 | A contradictory effective window is rejected | test_sc_effective_dates_hardening.py::test_sc_contradictory_effective_window_rejected · ::test_sc_contradictory_effective_window_on_patch_rejected · contract::test_service_catalog__effective_window__contradictory_400 | ✅ |
| 3 | Effective dates cannot change once the version is active | test_sc_effective_dates_hardening.py::test_sc_effective_dates_immutable_once_active | ✅ |
| 4 | Activation before validFrom is refused | test_sc_effective_dates_hardening.py::test_sc_activation_before_valid_from_refused | ✅ |
| 5 | Activation after validFrom succeeds | test_sc_effective_dates_hardening.py::test_sc_activation_after_valid_from_succeeds | ✅ |
| 6 | An expired active version is retired by maintenance | test_sc_sweep.py::test_expired_active_version_is_retired_with_one_event | ✅ |
| 7 | An expired specification used by an active rule is not retired | test_sc_sweep.py::test_expired_spec_used_by_active_rule_is_not_retired | ✅ |
| 8 | Decomposition of an in-flight order is unaffected by expiry | test_sc_sweep.py::test_retirement_never_alters_content | ✅ |
| 9 | A created rule defaults to dev | test_sc_environment_hardening.py::test_sc_created_rule_defaults_to_dev | ✅ |
| 10 | Direct authoring in test is forbidden | test_sc_environment_hardening.py::test_sc_direct_authoring_in_test_is_forbidden_403 (TEST-CAT-4 fixed b3992656: create attaches the environment; forbid fires → 403) | ✅ |
| 11 | The collection is filterable by environment | test_sc_environment_hardening.py::test_sc_collection_filterable_by_environment (TEST-CAT-5 fixed b3992656: handler wires the filter; xfail lifted cac86039) | ✅ |
| 12 | A promotion request is created and pending | test_sc_promotions.py::test_create_promotion_request_succeeds | ✅ |
| 13 | A decomposition rule can be promoted | test_sc_promotions.py::test_create_rule_promotion_succeeds | ✅ |
| 14 | Skipping an environment is rejected | test_sc_promotions.py::test_create_skip_environment_returns_400 | ✅ |
| 15 | Re-submission with the same idempotency key returns the original result | test_sc_promotions.py::test_create_idempotency_replay | ✅ |
| 16 | The requester cancels a pending request | test_sc_promotions.py::test_cancel_succeeds | ✅ |
| 17 | A caller without the role cannot raise a promotion | test_sc_promotions.py::test_create_cedar_deny_returns_403 | ✅ |
| 18 | Self-approval is refused | test_sc_promotions.py::test_approve_self_approval_returns_409 | ✅ |
| 19 | An approver rejects with a reason | test_sc_promotions.py::test_reject_succeeds | ✅ |
| 20 | Approval is blocked while validFrom is in the future | test_sc_promotions.py::test_approve_not_yet_effective_returns_409 | ✅ |
| 21 | A registered listener receives the promotion event | test_sc_promotion_hardening.py::test_event_creation_publishes_exactly_one_invariant_envelope (unit) | 🔶 |
| 22 | Creation on a non-active source is refused | test_sc_promotions.py::test_create_non_active_source_returns_409 | ✅ |
| 23 | Approval re-checks that the source is still active | test_sc_promotions.py::test_approve_source_not_active_returns_409 | ✅ |
| 24 | Approval of a source whose validTo has passed is refused | test_sc_promotions.py::test_approve_source_expired_returns_409 | ✅ |
| 25 | Approval publishes the promotion event | test_sc_promotion_hardening.py::test_event_spec_approval_publishes_promoted_envelope_with_invariants | ✅ |
| 26 | Approval promotes a service specification into test | test_sc_promotions.py::test_approve_spec_promotion_applies_atomically | ✅ |
| 27 | Promoting a rule retires the target environment's active rule | test_sc_promotions.py::test_approve_rule_promotion_retires_predecessor_and_upserts_head | ✅ |
| 28 | A future validFrom blocks application | test_sc_promotions.py::test_approve_not_yet_effective_returns_409 | ✅ |
| 29 | Rollback restores the previous rule version | test_sc_promotions.py::test_rollback_rule_restores_previous_rule | ✅ |
| 30 | Rolling back a first promotion leaves no active version | test_sc_promotions.py::test_rollback_first_promotion_leaves_no_active | ✅ |
| 31 | An older promotion cannot be rolled back out of order | test_sc_promotions.py::test_rollback_not_most_recent_returns_409 · test_sc_promotion_concurrency.py::test_ct_p2_rollback_racing_a_newer_promotion_is_refused (concurrent pin) | ✅ |
| 32 | Rollback without a reason is rejected | test_sc_promotions.py::test_rollback_without_reason_returns_400 | ✅ |
| 33 | A rule activation is audited with prior and new values | test_audit_trail.py::test_rule_activation_is_audited_with_prior_retirement | ✅ |
| 34 | A rejected transition writes no audit record | test_audit_trail.py::test_rejected_transition_writes_no_audit_record | ✅ |
| 35 | The audit trail is filterable and paginated | test_audit_records.py::test_list_audit_records_filters_paging_headers | ✅ |
| 36 | Audit records cannot be modified | test_audit_records.py::test_collection_write_methods_are_refused_with_405 · contract::test_service_catalog__audit_record__write_methods_refused_405 | ✅ |
| 37 | Unauthenticated audit reads are rejected | test_audit_records.py::test_unauthenticated_audit_reads_are_rejected · contract::test_service_catalog__promotion_and_audit__unauthenticated_401 | ✅ |

**Coverage: 82/82 scenarios have a passing test.** (sc-10 + sc-11 now pass after the
TEST-CAT-4/5 fixes; the two xfail-strict pins were lifted and hold.) 2 unit-pinned with the
deployed-listener leg pending the task-12 deploy (pc-30, sc-21) — the unit leg is the passing
test; the deployed listener is a deploy-stage smoke concern.

## Suites

| Suite | Command | Passed | Failed | Skipped/Xfailed | Duration |
|---|---|---|---|---|---|
| product-catalog (unit+integration) | `uv run pytest services/product-catalog/tests --cov=product_catalog` | 347 | 0 | 0 | ~5 s |
| service-catalog (unit+integration) | `uv run pytest services/service-catalog/tests --cov=service_catalog` | 686 | 0 | **0 xfailed** (TEST-CAT-3/5 pins lifted, now passing) | ~16 s |
| contract suites, both catalogs (Schemathesis) | `uv run --with schemathesis pytest tests/contract/test_product_catalog_contract.py tests/contract/test_service_catalog_contract.py` | **242** | **0** (TEST-CAT-1 ST108 + TEST-CAT-2 ST201 fixed) | 0 | ~54 s |
| hardening / environment / concurrency / preread | the five group-10 files + `test_sc_environment_preread.py` | 46 | 0 | 0 | <1 s |
| DSQL-subset cloud (task 10.5) | `GALAXY_RUN_CLOUD_TESTS=1 AWS_PROFILE=aws-toolkit … pytest tests/integration/test_catalog_dsql_subset_dev.py` | **8** | **0** | 8 skipped by default | ~19 min (async index jobs are slow on the free-plan cluster) |

The first pass's 2 contract failures (TEST-CAT-1 / TEST-CAT-2) are **fixed** — the contract
suites are green (242 passed, 0 failed). The service-catalog suite's 2 xfailed (TEST-CAT-3/5)
are **lifted and passing** (0 xfailed).

## Coverage (changed packages; threshold 80% lines)

| Package | Lines % | Notes |
|---|---|---|
| product_catalog | **93%** (1854 stmts, 132 miss) | every module ≥ 87%; promotions.py 88%, audit.py 88% |
| service_catalog | **95%** (3027 stmts, 160 miss) | every module ≥ 81%; the TEST-CAT-3 stale-event path + the m-2423 pre-read paths are now covered |
| py-common (`galaxy_common`) | **94%** (1493 stmts, 94 miss) | changed **additively** by e040c759 — `audit.py` +145 (catalog column shape, CATALOG_ACTIONS/CATALOG_ENVIRONMENTS, environment field), `policy.py` +23 (require_environment TM-01); audit.py 98%, policy.py 88%; 429 passed — re-run + verified by test-engineer (board m-2455 / RC-CAT-3) |

All three changed packages clear the 80% gate (service-catalog rose 94% → 95% on the fixes + the
preread pins). **Correction (RC-CAT-3 / board m-2455):** an earlier revision of this report stated
py-common "was not changed by this change" — that note was inaccurate. e040c759 **does** change
py-common additively (`galaxy_common/audit.py` +145, `galaxy_common/policy.py` +23); the order
components' delivered `AuditWriter` shape is preserved (the catalog shape is opt-in, backward
compatible), and py-common clears the gate at 94% line coverage.

## Defects

**All five are FIXED and verified green in this re-test** (backend-developer: c6e54be0,
b3992656, cac86039; the m-2423 env-context gap in 8c49ca53). The table is retained for the
audit trail; the "Status" column records the fixing commit.

| Id | Severity | Status | Scenario / suite | Repro | Expected | Observed | Suspected file | Owner | Board |
|---|---|---|---|---|---|---|---|---|---|
| TEST-CAT-1 | major | **FIXED** c6e54be0 (exclude_none) | promotionRequest responses (contract ST108, both catalogs) | `uv run --with schemathesis pytest tests/contract/test_product_catalog_contract.py -k promotionRequest` | responses conform — omit unset fields (`exclude_none`, the repo/TMF convention) | `null` for approverId/appliedVersionId/rollbackPointVersionId/rejectionReason/decidedAt/rolledBackAt/createdAt/updatedAt (non-nullable `type: string`) | services/{product,service}-catalog/src/…/promotions.py `promotion_to_resource` | backend-developer | m-2406 |
| TEST-CAT-2 | major | **FIXED** c6e54be0 (minLength 1) | POST /productSpecification (contract ST201) | `uv run --with schemathesis pytest tests/contract/test_product_catalog_contract.py -k productSpecification` | 400 — `ServiceSpecificationRef.id` minLength 1 enforced | 201 — empty `serviceLinks[].serviceSpecification.id` accepted | services/product-catalog/src/product_catalog/domain.py `validate_service_links` | backend-developer | m-2407 |
| TEST-CAT-3 | major | **FIXED** b3992656 (explicit 'retired') | SC apply predecessor event (10.4) | `uv run pytest services/service-catalog/tests/test_sc_promotion_hardening.py::test_event_spec_apply_emits_applied_active_and_predecessor_retired` (xfail-strict) | predecessor event reports `retired` | predecessor event reports stale `active` (dict loaded pre-retire; pc passes `new_status` explicitly) | services/service-catalog/src/service_catalog/promotions.py `_apply_spec_promotion` / events.py `write_spec_state_change_event` | backend-developer | m-2409 |
| TEST-CAT-4 | major | **FIXED** b3992656 (env on create authorize) | SC direct-authoring 403 (10.2, sc-10) | SC spec/rule create naming a non-dev environment through the router with a has-guarded-forbid policy client | 403 (forbid fires) | create path calls `web.authorize_manage()` with no `extra_context`/`require_environment` — forbid never sees the environment key (pc passes it) | services/service-catalog/src/service_catalog/spec_handlers.py + web.py | backend-developer | m-2410 |
| TEST-CAT-5 | major | **FIXED** b3992656 (filter wired) | SC collection filterable by environment (10.2, sc-11) | `uv run pytest services/service-catalog/tests/test_sc_environment_hardening.py::test_sc_collection_filterable_by_environment` (xfail-strict) | `?environment=` filters the spec collection | `_list_filters` drops `environment` (service-level filter is dead code) | services/service-catalog/src/service_catalog/spec_handlers.py `_list_filters` | backend-developer | m-2411 |

TEST-CAT-4 was the highest-risk of the five (if the deployed has-guarded forbid fails closed on
the missing context key, every SC create would be denied). It is fixed (b3992656: the create path
attaches the payload's environment) and verified at the unit level by
`test_sc_environment_hardening.py::test_sc_direct_authoring_in_test_is_forbidden_403` (a create
naming `test` is 403 with `context.environment == "test"` attached). The deployed-policy
confirmation is the dev smoke (task 12.2, "create naming prod → 403"). The m-2423 env-context
gap (patch/delete/link + pattern mutations) is fixed in 8c49ca53 and pinned by the 10 tests in
`test_sc_environment_preread.py` (verified against the four risky spots in board m-2436).

## Cloud check (task 10.5) — DSQL subset, PRE-DEPLOY VALIDATION GATE: **PASSED**

**Purpose.** Two deploy attempts failed on DSQL-incompatible migration SQL (m-2529: `DEFAULT`
on `ADD COLUMN`; m-2538: `NOT VALID` before `CHECK`). Local Postgres is more permissive than
Aurora DSQL, so the cloud run is the source of truth (design › Test design hooks › DSQL subset
check; › Migration Plan). This gate proves the FIXED SQL (53770eb3) is DSQL-acceptable
end-to-end BEFORE the re-deploy.

**Method (strongly-preferred leg — full replay of the actual SQL).**
`tests/integration/test_catalog_dsql_subset_dev.py` (rewritten; `@pytest.mark.cloud`) replays
the **actual migration files byte-identical** — product 0001-0029, service 0001-0054 — through
the **actual deploy migration runners** (`infra/lambda/{product,service}-catalog-migrations`,
the exact code the CFN custom resources run, including the 626a55c4 VALIDATE-job waiting)
against the **dev DSQL cluster** (`25ui3v6nlfd2mtvpbwljdyjvfa`, us-east-2, user `admin`).
Isolation: DSQL does not support `CREATE DATABASE` (probed: `FeatureNotSupported`), so the
replay runs in a scratch **schema** (`t105_gate`) pinned via `search_path` — every unqualified
statement lands there; the live `public` schema is snapshotted before/after and asserted
untouched. `DROP SCHEMA … CASCADE` removes everything (including the scratch
`schema_migrations` ledger) in teardown. The service chain is replayed in two phases (0001-0044,
then 0045-0054) with a rule-head guard row injected between them, so the copy-swap backfill is
proven to carry live guard state verbatim.

**Result: 8/8 passed — twice** (run 2026-12-21, ~19 min each — each async index job takes
~30-60 s on this free-plan cluster; the runners' `CALL sys.wait_for_job` waits were all
exercised for real). A confirmation re-run (flaky-test rule) passed 8/8 as well; the only diff
between the two runs is annotation-only type fixes (mypy `--strict` clean, ruff clean,
behavior-identical). Recorded gate run: 8/8 green:

| Test | Proves |
|---|---|
| `test_replay_applies_every_fixed_migration` | every statement of the fixed chain (product 29 + service 54) applies on DSQL through the deploy runners |
| `test_ledger_records_every_version` | all 83 versions recorded in the scratch ledger |
| `test_runner_rerun_is_a_noop` | idempotent re-run applies nothing (the re-deploy's migration step is a no-op gate) |
| `test_runner_waited_on_every_async_job` | every `CREATE [UNIQUE] INDEX ASYNC` **and** `ALTER TABLE ASYNC … VALIDATE CONSTRAINT` job id is waited on with `CALL sys.wait_for_job` (626a55c4) — asserted per statement against the recorded call sequence |
| `test_widened_constraints_accept_old_dev_traffic` | the widened `(family, environment, version)` uniqueness accepts the old dev-only version numbering unchanged (D2 equivalence); the widening is live (same version in another environment now allowed); the enum/window CHECKs are enforced (`staging`, NULL, `valid_to <= valid_from` all refused) |
| `test_rule_head_copy_swap_preserved_guard_state` | the guard row injected pre-swap survived `CREATE TABLE v2` / `INSERT…SELECT` / `DROP TABLE` / `RENAME TO` verbatim (environment `dev`, `row_version` 3, `active_rule_id` intact); the widened PK accepts a second environment |
| `test_new_tables_accept_representative_rows` | promotion-request / family-guard / audit-record tables (both components) accept their representative rows; enum CHECKs + jsonb defaults enforced |
| `test_public_schema_untouched` | the live `public` tables/indexes and the live ledger are byte-identical to the pre-run snapshot |

**Statement forms exercised** (the ones the migrations actually use): `ALTER TABLE ADD COLUMN`
with NO DEFAULT + idempotent `UPDATE` backfills; `ADD CONSTRAINT <name> CHECK (…) NOT VALID`
(**NOT VALID as a suffix** — the m-2538 fix); `ALTER TABLE ASYNC … VALIDATE CONSTRAINT` + the
runner's job waiting; `CREATE [UNIQUE] INDEX ASYNC` + job waiting; `DROP CONSTRAINT`; the
rule-head copy-swap; `CREATE TABLE` shapes with enum CHECKs/defaults/jsonb defaults.

**Gate verdict: the fixed migration SQL is DSQL-acceptable end-to-end. The re-deploy is
unblocked** — no statement in product 0011-0029 / service 0025-0054 was rejected by DSQL.

### Observations recorded by the gate (non-blocking)

1. **Rollback inertness caveat (minor — factory/technical-designer).** Migration Plan step 4
   claims the new tables/columns are "inert if the code is reverted (the widened constraints
   accept the old dev-only traffic unchanged)". The **widened unique constraint** claim holds
   (verified above). But the new `environment` CHECK is **NOT NULL** (`environment IS NOT NULL
   AND environment IN (…)`), and the pre-change code inserts **without** `environment`
   (verified: `e040c759^` repository.py `_INSERT_SPEC` column list). So a code revert onto the
   migrated schema would 500 on every new spec/rule creation until the new code is back. This
   only bites on a revert (not on the re-deploy, which ships the new code); the design's
   rollback claim is narrower than it reads. Raised as a board red-flag for the factory to
   route (design wording or an accepted risk) — **not** a migration-SQL defect.
2. **py-common `galaxy_common.db.migrate` still waits only for `CREATE [UNIQUE] INDEX ASYNC`**
   (`packages/py-common/src/galaxy_common/db.py` `_is_async_index_ddl`) — it does **not** await
   `ALTER TABLE ASYNC … VALIDATE CONSTRAINT` jobs. The **deploy path** is unaffected: the
   catalog deploys ride the lambda runners, which wait on both forms (626a55c4 — verified by
   `test_runner_waited_on_every_async_job` above). The py-common runner is used by local test
   setup and other components; the earlier note (task 1.2, queued for devops) stands as a
   recorded gap, not a blocker for this change.
3. **OCC races are real but absorbed.** DSQL async index jobs commit their schema change in
   their own transaction, so a DDL transaction can transiently lose an OCC race (`OC000`/
   `OC001`) — observed during gate development. The deploy runner has no retry by design (at
   deploy time the custom resource is the sole writer; a failed deploy re-runs idempotently).
   The gate suite retries the idempotent replay (up to 5 attempts) on serialization failures;
   the final green run completed without exhausting retries.

### Prior blocker (resolved)

The first pass recorded this check as BLOCKED-on-credentials (`aws login --profile aws-toolkit`
expired). Credentials are valid again; the suite ran and passed. The stale first-pass suite
(pinned the OLD broken SQL forms — `ADD COLUMN … DEFAULT`, `NOT VALID` before `CHECK` — and was
never run) was **rewritten** as the replay gate above.

## Agent evals

N/A — this change ships no agents/MCP/UI (design › Workflows, Integration, MCP and agents, UI:
those groups are intentionally absent).

## Dependency audits (task 10.6)

- `npm audit --omit=dev` → **0 vulnerabilities**.
- `uvx pip-audit` → **No known vulnerabilities found**.

## Re-test result (this run)

The local regression is **green**: contract suites 242 passed / 0 failed (TEST-CAT-1/2 cleared),
service-catalog 686 passed / 0 xfailed (TEST-CAT-3/5 pins lifted and passing), product-catalog
347 passed, coverage 93% / 95%, audits clean (re-confirmed: `npm audit --omit=dev` 0,
`uvx pip-audit` none). TEST-CAT-4 is verified by the new create-403 pin; the m-2423 env-context
fix is verified by the 10 preread pins (board m-2436 answered). **82/82 scenarios traced.**

**Task 10.5 (cloud DSQL-subset check) — DONE, PASSED** (› Cloud check): the fixed migration SQL
replayed byte-identical through the deploy runners on the dev DSQL cluster, 8/8 green; the
re-deploy is unblocked. Two non-blocking observations recorded there (rollback-inertness caveat
for the environment NOT NULL CHECK — board red-flag to the factory; py-common runner's
CREATE-INDEX-only job wait — recorded gap, deploy path unaffected). **No open test-stage items
remain for this change.**