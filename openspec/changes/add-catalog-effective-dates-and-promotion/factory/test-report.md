# Test report: add-catalog-effective-dates-and-promotion

Verdict: **FAIL** (exit criteria not met — 5 open defects owned by backend-developer, 2 spec scenarios blocked, cloud check blocked on `aws login`; see Defects and §Cloud)
Run: 2026-12-20T12:31Z · git `6d566f05` · agent: test-engineer (group 10, tasks 10.1–10.6)

This stage completed the catalog test hardening. The previous attempt errored (output token
limit) and left uncommitted work; that work was assessed (it is sound and green), completed
(gaps below), and is committed by this report. **The contract suites are RED at HEAD** — two
pre-existing defects (verified by stashing the uncommitted test work: the failures reproduce
without it) — plus three further defects found while writing the group-10 tests. All five are
reported to backend-developer on the board; none are worked around.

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
| 10 | Direct authoring in test is forbidden | ⛔ TEST-CAT-4 (m-2410): SC create path omits the TM-01 environment context. Forbid policy TEXT pinned at infra/test/service-catalog-stack.test.ts; product-catalog mirror test_effective_dates_environments.py::test_direct_authoring_in_prod_is_forbidden_403 | ⛔ |
| 11 | The collection is filterable by environment | ⛔ TEST-CAT-5 (m-2411): SC spec handler drops the environment filter. xfail-strict test_sc_environment_hardening.py::test_sc_collection_filterable_by_environment | ⛔ |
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

**Coverage: 80/82 scenarios have a passing test.** 2 blocked by defects (sc-10, sc-11).
2 unit-pinned with the deployed-listener leg pending the task-12 deploy (pc-30, sc-21).

## Suites

| Suite | Command | Passed | Failed | Skipped/Xfailed | Duration |
|---|---|---|---|---|---|
| product-catalog (unit+integration) | `uv run pytest services/product-catalog/tests --cov=product_catalog` | 347 | 0 | 0 | ~4 s |
| service-catalog (unit+integration) | `uv run pytest services/service-catalog/tests --cov=service_catalog` | 673 | 0 | 2 xfailed (TEST-CAT-3, TEST-CAT-5) | ~14 s |
| product-catalog contract (Schemathesis) | `uv run --with schemathesis pytest tests/contract/test_product_catalog_contract.py` | 98 | **2** (TEST-CAT-1 ST108, TEST-CAT-2 ST201) | 0 | ~24 s |
| service-catalog contract (Schemathesis) | `uv run --with schemathesis pytest tests/contract/test_service_catalog_contract.py` | 142 | 0 | 0 | ~32 s |
| DSQL-subset cloud (task 10.5) | `GALAXY_RUN_CLOUD_TESTS=1 … pytest tests/integration/test_catalog_dsql_subset_dev.py` | — | — | 3 skipped by default; **blocked on `aws login`** | — |

The 2 contract failures are **pre-existing at HEAD** (reproduced with the uncommitted test work
stashed) — they are the TEST-CAT-1 / TEST-CAT-2 defects, not regressions from this stage.

## Coverage (changed packages; threshold 80% lines)

| Package | Lines % | Notes |
|---|---|---|
| product_catalog | **93%** (1850 stmts, 131 miss) | every module ≥ 87%; promotions.py 88%, audit.py 88% |
| service_catalog | **94%** (3003 stmts, 168 miss) | every module ≥ 81%; events.py 81% (the TEST-CAT-3 stale-event path), promotions.py 89% |

Both changed packages clear the 80% gate. (py-common was not changed by this change — the
shared `AuditWriter` is reused, design D8.)

## Defects

| Id | Severity | Scenario / suite | Repro | Expected | Observed | Suspected file | Owner | Board |
|---|---|---|---|---|---|---|---|---|
| TEST-CAT-1 | major | promotionRequest responses (contract ST108, both catalogs) | `uv run --with schemathesis pytest tests/contract/test_product_catalog_contract.py -k promotionRequest` | responses conform — omit unset fields (`exclude_none`, the repo/TMF convention) | `null` for approverId/appliedVersionId/rollbackPointVersionId/rejectionReason/decidedAt/rolledBackAt/createdAt/updatedAt (non-nullable `type: string`) | services/{product,service}-catalog/src/…/promotions.py `promotion_to_resource` | backend-developer | m-2406 |
| TEST-CAT-2 | major | POST /productSpecification (contract ST201) | `uv run --with schemathesis pytest tests/contract/test_product_catalog_contract.py -k productSpecification` | 400 — `ServiceSpecificationRef.id` minLength 1 enforced | 201 — empty `serviceLinks[].serviceSpecification.id` accepted | services/product-catalog/src/product_catalog/domain.py `validate_service_links` | backend-developer | m-2407 |
| TEST-CAT-3 | major | SC apply predecessor event (10.4) | `uv run pytest services/service-catalog/tests/test_sc_promotion_hardening.py::test_event_spec_apply_emits_applied_active_and_predecessor_retired` (xfail-strict) | predecessor event reports `retired` | predecessor event reports stale `active` (dict loaded pre-retire; pc passes `new_status` explicitly) | services/service-catalog/src/service_catalog/promotions.py `_apply_spec_promotion` / events.py `write_spec_state_change_event` | backend-developer | m-2409 |
| TEST-CAT-4 | major | SC direct-authoring 403 (10.2, sc-10) | SC spec/rule create naming a non-dev environment through the router with a has-guarded-forbid policy client | 403 (forbid fires) | create path calls `web.authorize_manage()` with no `extra_context`/`require_environment` — forbid never sees the environment key (pc passes it) | services/service-catalog/src/service_catalog/spec_handlers.py + web.py | backend-developer | m-2410 |
| TEST-CAT-5 | major | SC collection filterable by environment (10.2, sc-11) | `uv run pytest services/service-catalog/tests/test_sc_environment_hardening.py::test_sc_collection_filterable_by_environment` (xfail-strict) | `?environment=` filters the spec collection | `_list_filters` drops `environment` (service-level filter is dead code) | services/service-catalog/src/service_catalog/spec_handlers.py `_list_filters` | backend-developer | m-2411 |

TEST-CAT-4 may be a **blocker** if the deployed has-guarded forbid fails closed on the missing
context key (every SC create denied) — the owner should verify against the deployed policy; the
dev smoke (task 12.2, "create naming prod → 403") will confirm.

## Cloud check (task 10.5) — BLOCKED on credentials

`tests/integration/test_catalog_dsql_subset_dev.py` (written, `@pytest.mark.cloud`, skips
cleanly by default) exercises the change's DSQL-subset statements — `ADD COLUMN … DEFAULT`,
`ADD CONSTRAINT … NOT VALID`, `ALTER TABLE ASYNC … VALIDATE CONSTRAINT`, `CREATE UNIQUE INDEX
ASYNC`, `DROP CONSTRAINT`, and the rule-head copy-swap (`CREATE TABLE v2` / `INSERT…SELECT` /
`DROP TABLE` / `RENAME TO`) — against a **scratch table** on the dev DSQL cluster (so it never
collides with the task-12.1 deploy), and confirms the widened constraints accept old dev-only
traffic. The gated run is **blocked**: `GALAXY_RUN_CLOUD_TESTS=1 AWS_PROFILE=aws-toolkit` fails
with `botocore.exceptions.LoginRefreshRequired: Your session has expired … reauthenticate using
'aws login'`. **The human must run `aws login --profile aws-toolkit`** (AGENTS.md §7), then:
`GALAXY_RUN_CLOUD_TESTS=1 AWS_PROFILE=aws-toolkit AWS_REGION=us-east-2 uv run pytest
tests/integration/test_catalog_dsql_subset_dev.py -q`.

### Migration-runner behaviour (recorded for task 1.2, devops)

`galaxy_common.db.migrate` (packages/py-common/src/galaxy_common/db.py:460) applies each
migration in its own transaction and waits for async jobs via `_wait_for_index_jobs`
(:524) — but `_is_async_index_ddl` (:517) matches **only** `create index async` /
`create unique index async`. It does **not** match `ALTER TABLE ASYNC … VALIDATE CONSTRAINT`,
so the runner does **not** currently await VALIDATE-constraint jobs. This is exactly the
task-1.2 concern (queued separately for devops-engineer): a swap-style migration whose
subsequent statement depends on a validated constraint could observe an unvalidated constraint.
Recorded here per the handoff; not fixed (test stage cannot modify production code).

## Agent evals

N/A — this change ships no agents/MCP/UI (design › Workflows, Integration, MCP and agents, UI:
those groups are intentionally absent).

## Dependency audits (task 10.6)

- `npm audit --omit=dev` → **0 vulnerabilities**.
- `uvx pip-audit` → **No known vulnerabilities found**.

## Re-test plan

After backend-developer fixes TEST-CAT-1…5: re-run the two contract suites (TEST-CAT-1/2 clear),
the two xfail-strict tests (TEST-CAT-3/5 will XPASS → remove the markers), add the SC
create-context 403 test (TEST-CAT-4), then the full per-package suites + coverage (regression)
and the cloud check once `aws login` is available. Verdict flips to PASS when every scenario has
a passing test, suites are green, coverage ≥ 80%, and no open blocker/major defects.