# Test report: assign-projects-through-user-groups

Verdict: **PASS** — merged-tree reconciliation re-run on HEAD `30cb56bf` (merge of
`origin/main` `c4c716df` docs-only on top of the reconciled tree `6851193a`; the only code
change since `a06da478`/`87695195` is `scripts/smoke_assign_through_groups.py`, the
D-SMOKE-1/D-SMOKE-2 smoke-script alignment — no product, contract, infra or test file differs):
this change's own suites are all green; `scripts/smoke_assign_through_groups.py --self-check`
passes 23/23 and `scripts/seed_pm_assignment_and_checklists.py --self-check` passes 45/45 (both
exit 0; the live smoke 30 PASS exit 0 on dev belongs to the deploy report, not re-run here).
D-1..D-5 and F-1 remain fixed; task 10.1/11.1 verified; 136/136 traceability rows
PASS, 0 unmapped), every changed package still exceeds the 80% line threshold (py-common 94%,
identity-access 93%, project-management 92%, project-portal 89.3%), and the three main-merged
findings M-1, M-2 and M-3 are reconciled and verified under the coordinator's grant. M-1: the
Studio shell/admin contract digest guard passes 10/10 with the Studio-admin-only no-delta proof
comparing its fixed commit range `896ec001..9ee9e47d` and the current-tree digests kept current
(identity-access 1.4.0). M-2: the Studio security infra source guard passes 15/15 with the
fixed-range `_added_lines` proof unchanged (not widened) and live current-tree checks for the
exact connect-src, one `wss://` host, exact API pick/runtime-config keys, no extra
origin/IAM/secret/resource construct and no publishing key. M-3: `test_plan_item_sites.py` no
longer mutates shared process env at collection/import (environment snapshot restored after
harness setup; module-scoped env-restoring fixture re-applies the harness defaults only for
its tests), so plan-item-sites + agent-runtime pass together in both orders (70 passed /
1 skipped each; 79 passed / 1 skipped with studio integration; each alone 31 and 39/1 skipped)
with `test_agent_runtime_and_mcp_gateway.py` untouched. All moved assertions and why are listed
under "Merged-tree reconciliation". Pre-existing D-6 (advisory minor, Studio styling, owner
frontend-developer) remains open; the live hosted run against the released dev environment
belongs to deploy stage 13.2.

Validation receipt: `0d1e1b97-2242-48bf-8040-3c7df2758404:1`
Implementation digest: `aeee478df93ad16848a72f70025c5361b961167be7675fd50c6697e000c7619c`
Run: 2027-01-02T03:46:05Z · `30cb56bf` (branch `change/assign-projects-through-user-groups`; merged tree with the three reconciled main-merged test guards, origin/main `c4c716df` docs-only merge, and the D-SMOKE smoke-script alignment)

## Scope and changes under test

Tasks 8.1–8.3 (harness and delivered-test alignment), 9.1–9.5 (contract, integration,
security, e2e suites, traceability and this report) and 11.1 (the hosted live-channel and
Studio event-hub e2e and the final run), plus the cycle-1 fixes for D-2/D-4, the cycle-2
re-test on `f75c5d13` (ADR-0055 renumber, D-1 fix, D-2/D-4 fixes) with the D-5 isolation
fix, and the post-10.1 final run on `b9517eb2`. Changed files (within the declared scope;
the re-test cycle also updated `tests/integration/test_pm_assignment_target_coverage.py`,
reserved in row 33 `Writes`):

- `tests/contract/identity_wsgi.py` — group-deletion guard wiring: healthy default (the
  `GALAXY_PM_API_ENDPOINT_PARAMETER` name, a validated API Gateway base URL and a
  project-management double answering `200` with `X-Total-Count: 0`), scriptable SSM/HTTP
  failure seams (malformed values, missing env, 401/403/404/500, timeout, connection error,
  redirect, malformed body), request/Authorization recording.
- `tests/contract/test_user_groups.py` — new guard case tests (409 `GroupOwnsProjects` and
  bounded message, 10-listed/120-char/`N more`; 503 mapping over ten failure modes and key
  reuse; malformed/missing SSM with no request and no token sent; forwarded headers on the
  204 path). Delivered `test_admin_deletes_user_group` and its exact 204 assertions are
  untouched.
- `tests/security/test_user_groups.py` — new guard security controls (non-admin 403 and
  unknown group 404 before any guard request; no existence oracle; 409/503 delete nothing and
  write no audit row; `group_deletion_blocked` metric; malformed SSM value never logged and
  never sent a token). Delivered audit-set assertion unchanged; the search-field allow-list
  gained the additive `displayName`/`userGroups` keys (identity-access 1.4.0).
- `tests/contract/project_management_wsgi.py` — seeds extended (`owner_group_id`, group rows,
  email/display-name precedence users including `pm-noemail`, the group admin/member and
  disabled fixtures), store-independent policy evaluator for the five group decisions,
  `on_call` scripting, `seed_group`/`seed_project`/`seed_group_project`/`seed_directory_user`.
- `tests/security/test_pm_assignment_policy.py` — only the pinned drift fragment
  `resourceTypes: ['ProjectCollection', 'ProjectRecord', 'UnassignedQueue', 'MyFollowUps',
  'GroupQueue']`.
- `tests/contract/test_project_management_contract.py` — operation count pin 91 → 93, the two
  new 401 cases, and explicit contract shapes for the additive owner fields, `ownerGroupId`
  filter, group-target rule pair, `groupQueue` paging/`fields=`/filter, `assignmentTarget`
  scope/kind/search, and the closed `CustomerProjectPatch`.
- `tests/contract/test_identity_access_contract.py` — explicit shapes for
  `User.displayName`/`userGroups` (recorded name over email over identifier), member
  `displayName`, and the 409 `GroupOwnsProjects` body. The conformance run added one
  documented exclusion: `positive_data_acceptance` for `GET /user`, because a whitespace-only
  `search` is schema-valid (`minLength: 1`) yet the contract documents a TMF 400 (pinned by
  the explicit test); no other status, `Error` or schema assertion is weakened.
- `tests/contract/test_assign_through_groups.py` (new, 15 tests) — `groupQueue`,
  `assignmentTarget`, `assign`/`transfer` with `targetGroupId`, claim separation, idempotency
  and the `Error` shapes driven through the extended project-management harness.
- `tests/security/test_assign_through_groups.py` (new, 13 tests) — real-Cedar matrix over the
  deployed policy text (5 new permits, 2 `has`-guards, policy count 20, `principal is User`,
  no `GroupTarget` permit, deny-by-absence for `internalReadOnly`/M2M `Client`), the ISS-1 /
  ADV-1 / ADV-7 claim refusal, m-5834 member assign/transfer denial, group-admin matrix and
  revocations, group queue read with no project access, eligible-target allow/deny and
  disclosure bounds, PGM group-target rule denial / admin allow, omitted `targetOwner` deny,
  non-owner transfer, policy/directory outage 503, no-event refusals, deletion guard 409/503
  and ADV-3 SSM base-URL validation, no publishing key in the runtime config/bundle.
- `tests/integration/test_assign_through_groups.py` (new, 9 tests) — real router over a local
  PostgreSQL 16 cluster built from the real migrations (`0160`–`0169`, `0022`), plus the
  deletion-guard end-to-end against the identity-access WSGI harness's scriptable double.
  All 9 pass after the D-1 backend fix and the D-4 test-side assertion corrections.
- `tests/integration/test_pm_assignment_target_coverage.py` (delivered, now in row 33
  `Writes`) — only line 472 changed (D-2): the rule-mode history assertion now expects the
  seeded rule id `r0000000-0000-4000-8000-000000000001`; every other delivered assertion is
  unchanged and all 13 tests pass.
- `tests/security/test_assign_through_groups.py` (cycle-2 D-5 fix) — the module-scoped moto
  fixture now runs under `idempotency_table_env()` (previously the imported helper was
  unused). This pins `IDEMPOTENCY_TABLE_NAME` to the shared project-management table for the
  module so the process-wide `IdempotencyGateway` binds its persistence layer to a table the
  next security module's moto mock creates; no test assertion changed.
- `tests/e2e/project-assignment.spec.ts` (new, 21 tests, mocked auth/API at the browser
  boundary; runs against a built portal preview) and
  `tests/e2e/project-portal-pm-workspace.spec.ts` (two additive picker/owner-by-name tests,
  suite-gated on credentials like the delivered spec).
- `tests/e2e/hosted-live-updates.spec.ts` (new, 12 tests; task 11.1) — the 7 hosted Portal
  live-channel scenarios and 5 hosted Studio event-hub-forwarding scenarios driven against the
  built previews with mocked PKCE/API/WebSocket and the hosting stack's exact response-header
  CSP injected per document, gated on `GALAXY_PORTAL_BASE_URL` / `GALAXY_STUDIO_BASE_URL`
  (skips cleanly when absent); the real hosted run is deploy stage 13.2.
- `infra/bin/galaxy.ts` (task 10.1 in `a18bb009`, coordinator turn — exactly the two additive
  prop lines `eventHubApiEndpoint: eventHub.apiEndpoint,` and
  `portalLiveChannelUrl: portalEvents.eventsRealtimeEndpoint,`) and
  `infra/test/web-hosting-stack.test.ts` (+15 lines: the wiring test that reads
  `infra/bin/galaxy.ts` and pins both lines).

## Traceability

Every `#### Scenario:` in the four spec deltas (identity-access 10, project-management 83,
project-portal 38, studio 5 = 136 rows; scenario names verbatim). Module aliases:

- `PM-UNIT` = `services/project-management/tests/test_assignment_handlers.py`;
  `PM-DOMAIN` = `test_assignment_domain.py`; `PM-CREATE` = `test_creation_path.py`;
  `PM-READS` = `test_reads.py`; `PM-WORKSPACE` = `test_pm_workspace_handlers.py`;
  `PM-WRITES` = `test_writes.py`;
  `PM-EVENTS` = `test_events.py`; `PM-REPO` = `test_repository.py`;
  `PM-POLICY` = `tests/security/test_pm_assignment_policy.py`;
  `PM-SEC` = `tests/security/test_project_management_security.py`.
- `PM-CONTRACT` = `tests/contract/test_project_management_contract.py` (updated);
  `ATG-CONTRACT` = `tests/contract/test_assign_through_groups.py` (new);
  `ATG-SEC` = `tests/security/test_assign_through_groups.py` (new);
  `ATG-INT` = `tests/integration/test_assign_through_groups.py` (new);
  `INT-TARGET` = `tests/integration/test_pm_assignment_target_coverage.py` (delivered,
  line-472 rule-mode assertion updated for D-2).
- `IA-UNIT-U` / `IA-UNIT-G` = `services/identity-access/tests/test_users.py` / `test_groups.py`;
  `IA-CONTRACT` = `tests/contract/test_identity_access_contract.py`;
  `UG-CONTRACT` = `tests/contract/test_user_groups.py`;
  `UG-SEC` = `tests/security/test_user_groups.py`;
  `SEC-CONFIG` = `tests/security/test_assign_through_groups.py`.
- `PORTAL-Q` / `PORTAL-GQ` / `PORTAL-PICK` / `PORTAL-REFUSAL` / `PORTAL-DETAIL` /
  `PORTAL-OVER` / `PORTAL-FOLLOW` / `PORTAL-RO` / `PORTAL-LIVE` = the
  `apps/project-portal/src/test/{queue,groupQueue,eligibleTargetDialog,refusal,projectDetail,
  oversightOverdue,followups,readOnly,liveEvents}.test.tsx` suites;
  `PORTAL-E2E` = `tests/e2e/project-assignment.spec.ts`;
  `PORTAL-PM-E2E` = `tests/e2e/project-portal-pm-workspace.spec.ts`.
- `INFRA` = the affected `infra/test/{web-hosting-stack,portal-events-stack,identity-stack,
  project-management-stack,identity-access-stack,pm-assignment-config}.test.ts` suites.
- `E2E` = `tests/e2e/hosted-live-updates.spec.ts` (new; task 11.1); these rows also carry the
  existing infra/unit evidence where noted.

All 136 rows are PASS after task 11.1: the hosted Portal live-channel and hosted Studio
event-hub scenarios now map to the named tests in `tests/e2e/hosted-live-updates.spec.ts`,
which passed against the built previews (12/12) and skip cleanly without the base URLs. The
CloudFront forwarding/CSP/banner wiring is pinned by the infra tests and runs live at deploy
stage 13.2. The integration legs that were marked `FAIL integration (D-1)` in the first report
are now PASS after the backend fix and the D-4 assertion corrections; the rule-mode scenario
also maps to `INT-TARGET::test_rule_with_valid_covering_target_assigns_owner_removes_queue_and_records_rule_mode`
(D-2).

| Capability | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| identity-access | The user directory provides a display name and group memberships | A directory search returns display names and group names | `IA-CONTRACT::test_user_reads_and_search_carry_display_name_and_user_groups`; `IA-UNIT-U::test_user_directory__search_returns_display_names_and_group_names` | PASS |
| identity-access | The user directory provides a display name and group memberships | A user with an email address and no recorded name is displayed by email | `IA-CONTRACT::test_user_reads_and_search_carry_display_name_and_user_groups`; `IA-UNIT-U::test_user_directory__get_user_reports_email_display_name_and_no_groups` | PASS |
| identity-access | The user directory provides a display name and group memberships | A user with neither a recorded name nor an email address is displayed by identifier | `IA-CONTRACT::test_user_reads_and_search_carry_display_name_and_user_groups`; `IA-UNIT-U::test_user_directory__get_user_without_name_or_email_uses_identifier` | PASS |
| identity-access | The user directory provides a display name and group memberships | A user read reports the groups the user belongs to | `IA-CONTRACT::test_user_reads_and_search_carry_display_name_and_user_groups`; `IA-UNIT-U::test_user_directory__get_user_lists_group_names_with_ids` | PASS |
| identity-access | The user directory provides a display name and group memberships | A user group read shows its members by display name | `IA-CONTRACT::test_group_and_member_reads_carry_member_display_names`; `IA-UNIT-G::test_group_read_shows_members_by_display_name` | PASS |
| identity-access | The user directory provides a display name and group memberships | The group admin member search still discloses no roles or assignments | `IA-CONTRACT::test_group_and_member_reads_carry_member_display_names`; `UG-SEC::test_group_admin_search_returns_user_fields_only_and_no_leak`; `IA-UNIT-U::test_user_directory__group_admin_search_discloses_no_roles_or_assignments` | PASS |
| identity-access | The user directory provides a display name and group memberships | Unauthenticated directory request is refused | `IA-CONTRACT::test_identity_access_api_conforms_to_contract`; `IA-UNIT-U::test_user_directory__unauthenticated_read_and_search_are_401` | PASS |
| identity-access | A user group that owns projects cannot be deleted | Deleting a group that owns a project is refused | `UG-CONTRACT::test_delete_group_owning_projects_is_409_group_owns_projects`; `UG-SEC::test_delete_guard_409_and_503_delete_nothing_write_no_audit_and_emit_metric`; `IA-CONTRACT::test_delete_user_group_owning_projects_409_shape_matches_contract`; `IA-UNIT-G::test_delete_group_owning_projects_is_409_group_owns_projects_nothing_deleted`; `ATG-SEC::test_security__deletion_guard_409_503_nothing_deleted_and_ssm_base_url_validation`; `ATG-INT::test_deletion_guard_end_to_end_against_project_management_stub` | PASS |
| identity-access | A user group that owns projects cannot be deleted | Deleting the group after its projects are reassigned succeeds | `UG-CONTRACT::test_delete_group_owning_projects_is_409_group_owns_projects`; `IA-UNIT-G::test_delete_group_after_reassignment_is_204_and_the_blocked_key_is_reusable`; `ATG-INT::test_deletion_guard_end_to_end_against_project_management_stub` | PASS |
| identity-access | A user group that owns projects cannot be deleted | A group that owns no project still deletes as delivered | `UG-CONTRACT::test_admin_deletes_user_group`; `UG-CONTRACT::test_delete_group_guard_empty_result_runs_delivered_delete_with_forwarded_headers`; `UG-SEC::test_successful_group_changes_write_expected_audit_actions_and_targets`; `IA-UNIT-G::test_delete_group_owning_no_projects_runs_guard_then_delivered_204` | PASS |
| project-management | Unassigned projects land in the unassigned queue | New project appears in the unassigned queue | `PM-UNIT::test_queue_lists_unassigned_and_gates_roles`; `PM-UNIT::test_unassigned_queue_returns_summary_only_entries`; `PM-CREATE::test_no_rule_match_leaves_project_in_queue` | PASS |
| project-management | Unassigned projects land in the unassigned queue | Queue entry does not grant project access | `PM-READS::test_unassigned_customer_is_refused_no_data`; `PM-SEC::test_a_unassigned_pm_refused_on_all_sixteen_operations`; `ATG-SEC::test_router__group_queue_read_routes_and_direct_project_read_still_403` | PASS |
| project-management | Unassigned projects land in the unassigned queue | Assignment removes the project from the queue | `PM-UNIT::test_claim_success_and_race_one_200_one_409`; `ATG-CONTRACT::test_admin_assigns_unassigned_project_to_group_with_event_and_history`; `PM-CONTRACT::test_claim_by_covering_pm_succeeds_records_history_and_publishes_event` | PASS |
| project-management | Unassigned projects land in the unassigned queue | Queue is refused for unauthorized readers | `PM-UNIT::test_queue_refused_for_unauthorized_role`; `PM-SEC::test_a_non_pm_non_ops_caller_write_denied` | PASS |
| project-management | Unassigned projects land in the unassigned queue | Unauthenticated queue request is refused | `PM-CONTRACT::test_new_operations_require_authentication`; `PM-READS::test_unauthenticated_request_is_refused_tmf_shape` | PASS |
| project-management | Unassigned projects land in the unassigned queue | A group assignment moves the project to the group's queue | `ATG-INT::test_admin_group_assignment_moves_project_from_unassigned_queue_to_group_queue`; `ATG-CONTRACT::test_admin_assigns_unassigned_project_to_group_with_event_and_history`; `PM-CONTRACT::test_group_queue_read_paging_fields_entries_and_validation` | PASS |
| project-management | Projects are claimed, assigned and transferred through authorized modes | Project manager claims an unassigned project | `PM-UNIT::test_claim_success_and_race_one_200_one_409`; `PM-CONTRACT::test_claim_by_covering_pm_succeeds_records_history_and_publishes_event` | PASS |
| project-management | Projects are claimed, assigned and transferred through authorized modes | Concurrent claims resolve to one winner | `PM-DOMAIN::test_two_claim_race_yields_exactly_one_winner_and_one_history_row`; `PM-UNIT::test_claim_success_and_race_one_200_one_409`; `ATG-CONTRACT::test_claim_of_person_owned_project_is_409_already_claimed_and_unauthenticated_401` | PASS |
| project-management | Projects are claimed, assigned and transferred through authorized modes | Claim by a project manager who does not cover the project's customer is rejected | `PM-UNIT::test_claim_uncovered_caller_is_400_invalid_target`; `PM-CONTRACT::test_claim_by_non_covering_pm_is_400_invalid_target_no_mutation_no_event`; `ATG-CONTRACT::test_claim_group_owned_project_member_200_non_member_403_without_group_name` | PASS |
| project-management | Projects are claimed, assigned and transferred through authorized modes | Program manager assigns a project manually | `PM-CONTRACT::test_assign_and_transfer_record_ownership_and_publish_events`; `PM-UNIT::test_assign_validates_target_coverage` | PASS |
| project-management | Projects are claimed, assigned and transferred through authorized modes | Owning project manager transfers a project | `PM-CONTRACT::test_assign_and_transfer_record_ownership_and_publish_events`; `PM-DOMAIN::test_transfer_mode_is_recorded` | PASS |
| project-management | Projects are claimed, assigned and transferred through authorized modes | Transfer by a project manager who does not own it is refused | `ATG-SEC::test_router__rule_group_target_pgm_deny_admin_allow_and_task_owner_omitted_deny`; `PM-UNIT::test_non_owner_pm_assign_or_transfer_on_owned_project_still_403` | PASS |
| project-management | Projects are claimed, assigned and transferred through authorized modes | Assignment to an invalid target is rejected | `ATG-CONTRACT::test_assign_and_transfer_target_validation_400_exact_messages`; `PM-CONTRACT::test_assignment_to_invalid_or_uncovered_target_is_400_invalid_target`; `PM-DOMAIN::test_coverage_guard_rejects_non_pm`; `PM-DOMAIN::test_coverage_guard_rejects_inactive_user` | PASS |
| project-management | Projects are claimed, assigned and transferred through authorized modes | Assignment to a target outside the project's customer coverage is rejected | `ATG-CONTRACT::test_assign_and_transfer_target_validation_400_exact_messages`; `PM-CONTRACT::test_assignment_to_invalid_or_uncovered_target_is_400_invalid_target`; `PM-DOMAIN::test_coverage_guard_rejects_uncovered_target` | PASS |
| project-management | Projects are claimed, assigned and transferred through authorized modes | Assignment fails closed when the identity directory is unreachable | `PM-CONTRACT::test_assignment_fails_closed_503_when_identity_directory_unreachable`; `PM-DOMAIN::test_coverage_guard_fails_closed_503_when_directory_unreachable`; `ATG-SEC::test_router__outages_fail_closed_503_and_refusals_publish_no_event` | PASS |
| project-management | Projects are claimed, assigned and transferred through authorized modes | Duplicate assignment submission is idempotent | `PM-UNIT::test_idempotent_replay_returns_the_original_body_without_second_write`; `ATG-CONTRACT::test_command_idempotency_key_required_replay_and_refused_key_reusable`; `PM-CONTRACT::test_claim_by_covering_pm_succeeds_records_history_and_publishes_event` | PASS |
| project-management | Projects are claimed, assigned and transferred through authorized modes | Admin assigns a project to a user group | `ATG-CONTRACT::test_admin_assigns_unassigned_project_to_group_with_event_and_history`; `ATG-INT::test_admin_group_assignment_moves_project_from_unassigned_queue_to_group_queue` | PASS |
| project-management | Projects are claimed, assigned and transferred through authorized modes | Admin assigns a project to themselves when eligible | `PM-UNIT::test_admin_assigns_themselves_when_eligible_is_200`; `PM-UNIT::test_admin_assigning_themselves_without_pm_role_is_400_naming_condition` | PASS |
| project-management | Projects are claimed, assigned and transferred through authorized modes | A project manager claims a project waiting in their group's queue | `ATG-INT::test_member_claims_from_group_queue_clears_group_owner`; `ATG-CONTRACT::test_claim_group_owned_project_member_200_non_member_403_without_group_name`; `ATG-SEC::test_router__claim_group_owned_member_allows_and_non_member_covering_pm_denies`; `PM-UNIT::test_member_claims_group_owned_project_is_200_and_clears_group` | PASS |
| project-management | Rule-based automatic assignment applies at project creation | Matching rule assigns the owner at creation | `PM-CREATE::test_rule_match_assigns_at_creation_not_in_queue`; `PM-DOMAIN::test_rule_first_match_wins_by_priority`; `PM-DOMAIN::test_rule_assignment_publishes_assignment_event_after_commit`; `INT-TARGET::test_rule_with_valid_covering_target_assigns_owner_removes_queue_and_records_rule_mode` | PASS |
| project-management | Rule-based automatic assignment applies at project creation | No matching rule leaves the project unassigned | `PM-CREATE::test_no_rule_match_leaves_project_in_queue`; `PM-DOMAIN::test_rule_no_match_leaves_unassigned` | PASS |
| project-management | Rule-based automatic assignment applies at project creation | Rule with an invalid target leaves the project unassigned | `PM-CREATE::test_deactivated_target_leaves_project_unassigned`; `PM-DOMAIN::test_rule_inactive_target_leaves_unassigned` | PASS |
| project-management | Rule-based automatic assignment applies at project creation | Rule target not covering the project's customer leaves the project unassigned | `PM-CREATE::test_non_covering_target_leaves_project_unassigned`; `PM-DOMAIN::test_rule_target_not_covering_leaves_unassigned` | PASS |
| project-management | Rule-based automatic assignment applies at project creation | Rule change takes effect for the next project | `PM-CREATE::test_rule_change_takes_effect_for_the_next_project` | PASS |
| project-management | Rule-based automatic assignment applies at project creation | Unauthorized rule maintenance is refused | `PM-UNIT::test_rule_patch_out_of_pgm_scope_is_403_unchanged`; `ATG-SEC::test_router__rule_group_target_pgm_deny_admin_allow_and_task_owner_omitted_deny` | PASS |
| project-management | Rule-based automatic assignment applies at project creation | Program manager maintains a rule within the oversight scope | `PM-UNIT::test_rule_create_audits_and_is_scoped`; `PM-UNIT::test_rule_patch_in_pgm_scope_is_200_audited`; `PM-POLICY::test_policy__pgm_oversight_read_assign_and_rule_scope_matrix` | PASS |
| project-management | Rule-based automatic assignment applies at project creation | Program manager rule maintenance outside the oversight scope is refused | `PM-UNIT::test_rule_patch_out_of_pgm_scope_is_403_unchanged`; `PM-POLICY::test_policy__pgm_oversight_read_assign_and_rule_scope_matrix` | PASS |
| project-management | Rule-based automatic assignment applies at project creation | A rule targeting a user group assigns the project to the group's queue | `PM-CREATE::test_rule_group_target_assigns_creation_to_group_queue`; `PM-DOMAIN::test_rule_group_target_assigns_project_to_group_queue`; `ATG-INT::test_group_target_rule_assigns_at_creation_and_deleted_group_leaves_unassigned` | PASS |
| project-management | Rule-based automatic assignment applies at project creation | A rule whose target group was deleted leaves the project unassigned | `PM-CREATE::test_rule_group_target_missing_leaves_project_unassigned`; `PM-DOMAIN::test_rule_group_target_missing_skips_target_group_missing`; `ATG-INT::test_group_target_rule_assigns_at_creation_and_deleted_group_leaves_unassigned` | PASS |
| project-management | Rule-based automatic assignment applies at project creation | A program manager cannot maintain a rule targeting a user group | `PM-UNIT::test_admin_creates_group_target_rule_and_pgm_is_403`; `PM-UNIT::test_pgm_cannot_patch_a_rule_to_a_group_target`; `ATG-SEC::test_router__rule_group_target_pgm_deny_admin_allow_and_task_owner_omitted_deny` | PASS |
| project-management | Tasks default to the project's project manager and are reassignable | Task defaults to the project's project manager | `PM-WRITES::test_create_task_without_owner_defaults_to_project_manager` | PASS |
| project-management | Tasks default to the project's project manager and are reassignable | Task on an unassigned project has no owner | `PM-WORKSPACE::test_follow_ups_drop_completed_bypassed_and_unassigned_tasks` | PASS |
| project-management | Tasks default to the project's project manager and are reassignable | Task on a group-owned project has no owner | `PM-WORKSPACE::test_group_owned_project_task_default_owner_is_null`; `ATG-INT::test_task_created_on_group_owned_project_has_no_owner` | PASS |
| project-management | Tasks default to the project's project manager and are reassignable | Task ownership cannot be given to a user group | `PM-WORKSPACE::test_task_transfer_to_user_group_is_refused_invalid_target`; `PM-UNIT::test_task_transfer_to_a_user_group_is_400_not_a_person`; `PM-DOMAIN::test_task_target_group_is_refused_before_the_active_user_check` | PASS |
| project-management | Tasks default to the project's project manager and are reassignable | Program manager reassigns a task | `PM-WORKSPACE::test_task_transfer_to_active_user_shows_new_owner_by_name`; `PM-CONTRACT::test_assignment_to_invalid_or_uncovered_target_is_400_invalid_target` | PASS |
| project-management | Tasks default to the project's project manager and are reassignable | Task reassignment to an active target is evented via the task update | `PM-WRITES::test_patch_task_owner_change_records_action_and_publishes_assignment_event` | PASS |
| project-management | Tasks default to the project's project manager and are reassignable | Task reassignment to an inactive target is rejected | `PM-WORKSPACE::test_task_transfer_to_unknown_target_keeps_active_user_refusal`; `PM-DOMAIN::test_coverage_guard_rejects_inactive_user` | PASS |
| project-management | Tasks default to the project's project manager and are reassignable | Unauthorized reassignment is refused | `PM-UNIT::test_non_owner_pm_assign_or_transfer_on_owned_project_still_403` | PASS |
| project-management | Tasks default to the project's project manager and are reassignable | A group admin cannot reassign a task on a group-owned project | `ATG-SEC::test_router__rule_group_target_pgm_deny_admin_allow_and_task_owner_omitted_deny`; `PM-WORKSPACE::test_group_owned_project_task_default_owner_is_null` | PASS |
| project-management | Projects assigned to a user group wait in that group's queue | Group queue lists the waiting project to a member | `PM-CONTRACT::test_group_queue_read_paging_fields_entries_and_validation`; `ATG-SEC::test_router__group_queue_read_routes_and_direct_project_read_still_403`; `PM-UNIT::test_group_queue_member_reads_page_with_paging_headers_and_fields`; `PM-DOMAIN::test_list_group_queue_scope_is_member_union_administered` | PASS |
| project-management | Projects assigned to a user group wait in that group's queue | Group admin reads the queue of the group they administer | `ATG-CONTRACT::test_group_queue_group_id_filter_and_outsider_403_no_oracle`; `ATG-SEC::test_router__group_queue_read_routes_and_direct_project_read_still_403`; `PM-UNIT::test_group_admin_reads_an_administered_group_queue` | PASS |
| project-management | Projects assigned to a user group wait in that group's queue | A caller outside the group cannot read its queue | `ATG-CONTRACT::test_group_queue_group_id_filter_and_outsider_403_no_oracle`; `ATG-SEC::test_router__group_queue_read_routes_and_direct_project_read_still_403`; `PM-UNIT::test_group_queue_named_group_filter_and_outsider_refusal`; `PM-UNIT::test_group_queue_refuses_callers_without_group_authority` | PASS |
| project-management | Projects assigned to a user group wait in that group's queue | Unauthenticated group queue request is refused | `ATG-CONTRACT::test_group_queue_401_400_and_policy_fail_closed_shapes`; `PM-CONTRACT::test_new_operations_require_authentication` | PASS |
| project-management | Projects assigned to a user group wait in that group's queue | Reading a group's queue does not grant project access | `ATG-SEC::test_router__group_queue_read_routes_and_direct_project_read_still_403` | PASS |
| project-management | Projects assigned to a user group wait in that group's queue | Assigning a project to another group moves it between queues | `ATG-CONTRACT::test_assign_between_groups_transfer_to_person_and_closed_project_409`; `PM-DOMAIN::test_transition_group_to_group` | PASS |
| project-management | Projects assigned to a user group wait in that group's queue | Idempotent re-submission of a group assignment returns the original result | `ATG-CONTRACT::test_command_idempotency_key_required_replay_and_refused_key_reusable`; `PM-UNIT::test_idempotent_replay_returns_the_original_body_without_second_write` | PASS |
| project-management | Projects assigned to a user group wait in that group's queue | Assigning a person-owned project to a group clears the person owner | `PM-DOMAIN::test_transition_person_to_group`; `ATG-SEC::test_policy__group_queue_claim_and_assign_matrix` | PASS |
| project-management | Platform admins assign any project to any user group or eligible person | Admin assigns a group-owned project to an eligible person | `PM-UNIT::test_admin_assigns_group_owned_project_to_eligible_person_is_200`; `PM-DOMAIN::test_transition_group_to_person`; `ATG-CONTRACT::test_assign_between_groups_transfer_to_person_and_closed_project_409` | PASS |
| project-management | Platform admins assign any project to any user group or eligible person | Admin reassigns a project between two groups | `PM-UNIT::test_admin_reassigns_group_owned_project_between_groups_is_200`; `ATG-CONTRACT::test_assign_between_groups_transfer_to_person_and_closed_project_409` | PASS |
| project-management | Platform admins assign any project to any user group or eligible person | Admin is not offered as a target when they are not eligible | `PM-UNIT::test_admin_assigning_themselves_without_pm_role_is_400_naming_condition`; `PM-UNIT::test_admin_assigns_themselves_when_eligible_is_200` | PASS |
| project-management | Platform admins assign any project to any user group or eligible person | Admin cannot assign to a user who is not an active project manager | `PM-UNIT::test_admin_assign_invalid_person_target_is_400_naming_condition`; `ATG-CONTRACT::test_assign_and_transfer_target_validation_400_exact_messages` | PASS |
| project-management | Platform admins assign any project to any user group or eligible person | Admin assignment of a closed project is refused | `PM-UNIT::test_closed_project_is_409_after_the_cedar_decision`; `ATG-CONTRACT::test_assign_between_groups_transfer_to_person_and_closed_project_409` | PASS |
| project-management | Platform admins assign any project to any user group or eligible person | Duplicate admin assignment is idempotent | `ATG-CONTRACT::test_command_idempotency_key_required_replay_and_refused_key_reusable`; `PM-UNIT::test_idempotent_replay_returns_the_original_body_without_second_write` | PASS |
| project-management | Group admins assign their groups' projects to group members | Group admin assigns a queued project to a member | `ATG-INT::test_group_admin_assigns_member_who_then_sees_project_in_my_follow_ups`; `ATG-CONTRACT::test_group_admin_assigns_member_and_refusals_name_the_failing_condition`; `ATG-SEC::test_router__claim_group_owned_member_allows_and_non_member_covering_pm_denies`; `PM-UNIT::test_group_admin_assigns_member_is_200_with_group_context` | PASS |
| project-management | Group admins assign their groups' projects to group members | A group admin who is a member assigns a queued project to themselves | `PM-UNIT::test_group_admin_who_is_member_assigns_themselves_is_200` | PASS |
| project-management | Group admins assign their groups' projects to group members | Group admin cannot assign to a user who is not a member of the group | `ATG-CONTRACT::test_group_admin_assigns_member_and_refusals_name_the_failing_condition`; `ATG-SEC::test_router__group_admin_assign_matrix_and_removed_authority`; `PM-UNIT::test_group_admin_assigning_non_member_is_403_naming_group` | PASS |
| project-management | Group admins assign their groups' projects to group members | Group admin cannot assign a project waiting in another group's queue | `ATG-CONTRACT::test_group_admin_assigns_member_and_refusals_name_the_failing_condition`; `ATG-SEC::test_router__group_admin_assign_matrix_and_removed_authority`; `PM-UNIT::test_group_admin_assigning_outside_groups_is_403_naming_condition` | PASS |
| project-management | Group admins assign their groups' projects to group members | Group admin cannot assign a project owned by a person | `ATG-CONTRACT::test_non_admin_group_target_403_and_group_admin_person_owned_403`; `ATG-SEC::test_router__group_admin_assign_matrix_and_removed_authority`; `PM-UNIT::test_group_admin_assigning_person_owned_project_is_403_naming_condition` | PASS |
| project-management | Group admins assign their groups' projects to group members | Group admin assigning to an ineligible member is refused | `ATG-SEC::test_router__group_admin_assign_matrix_and_removed_authority`; `PM-UNIT::test_group_admin_assigning_ineligible_member_is_400_naming_condition` | PASS |
| project-management | Group admins assign their groups' projects to group members | A caller who is neither admin nor group admin is refused | `ATG-CONTRACT::test_non_admin_group_target_403_and_group_admin_person_owned_403`; `PM-UNIT::test_non_admin_naming_a_group_target_is_403`; `PM-UNIT::test_plain_pm_assigning_group_owned_project_is_403_generic` | PASS |
| project-management | Group admins assign their groups' projects to group members | A removed group admin is refused on the next request | `ATG-SEC::test_router__group_admin_assign_matrix_and_removed_authority`; `PM-UNIT::test_removed_group_admin_is_403_on_the_next_request` | PASS |
| project-management | Group admins assign their groups' projects to group members | Duplicate group-admin assignment is idempotent | `ATG-CONTRACT::test_command_idempotency_key_required_replay_and_refused_key_reusable`; `PM-UNIT::test_idempotent_replay_returns_the_original_body_without_second_write` | PASS |
| project-management | Assignment targets are offered as searchable eligible lists | Eligible person list for a project offers only eligible people with names and groups | `PM-CONTRACT::test_assignment_target_scope_kind_search_and_validation`; `ATG-SEC::test_router__assignment_target_allow_deny_and_no_disclosure`; `PM-UNIT::test_assignment_target_person_list_for_admin_offers_only_eligible_people`; `PM-UNIT::test_assignment_target_owner_pm_reads_and_other_pm_is_403` | PASS |
| project-management | Assignment targets are offered as searchable eligible lists | The platform admin is a listed target only when eligible | `PM-UNIT::test_assignment_target_person_list_for_admin_offers_only_eligible_people` | PASS |
| project-management | Assignment targets are offered as searchable eligible lists | Group admin's eligible list offers only eligible members of the group | `PM-CONTRACT::test_assignment_target_scope_kind_search_and_validation`; `ATG-SEC::test_router__assignment_target_allow_deny_and_no_disclosure`; `PM-UNIT::test_assignment_target_group_owned_project_group_admin_only_and_member_filtered`; `PM-DOMAIN::test_eligible_person_list_for_the_owning_groups_admin_filters_to_members` | PASS |
| project-management | Assignment targets are offered as searchable eligible lists | The owning project manager's transfer list offers the eligible people | `ATG-SEC::test_router__assignment_target_allow_deny_and_no_disclosure`; `PM-UNIT::test_assignment_target_owner_pm_reads_and_other_pm_is_403` | PASS |
| project-management | Assignment targets are offered as searchable eligible lists | Platform admin's group list offers every user group by name | `PM-CONTRACT::test_assignment_target_scope_kind_search_and_validation`; `ATG-SEC::test_router__assignment_target_allow_deny_and_no_disclosure`; `PM-UNIT::test_assignment_target_group_list_is_admin_only`; `PM-DOMAIN::test_eligible_targets_kind_group_is_admin_only_and_lists_groups` | PASS |
| project-management | Assignment targets are offered as searchable eligible lists | Task transfer list offers active users with names and groups | `PM-CONTRACT::test_assignment_target_scope_kind_search_and_validation`; `PM-UNIT::test_assignment_target_task_list_excludes_the_current_owner`; `PM-DOMAIN::test_eligible_task_targets_exclude_the_current_owner_and_inactive_users` | PASS |
| project-management | Assignment targets are offered as searchable eligible lists | Searching the list matches display names and group names | `PM-CONTRACT::test_assignment_target_scope_kind_search_and_validation`; `PM-UNIT::test_assignment_target_search_matches_display_and_group_names`; `PM-DOMAIN::test_eligible_target_search_matches_display_name_and_group_name` | PASS |
| project-management | Assignment targets are offered as searchable eligible lists | A caller who may not assign or transfer is refused the list | `ATG-CONTRACT::test_assignment_target_404_unknown_scope_403_non_assigner_and_503_directory`; `ATG-SEC::test_router__assignment_target_allow_deny_and_no_disclosure`; `PM-UNIT::test_assignment_target_owner_pm_reads_and_other_pm_is_403` | PASS |
| project-management | Assignment targets are offered as searchable eligible lists | An unreadable directory refuses the list | `ATG-CONTRACT::test_assignment_target_404_unknown_scope_403_non_assigner_and_503_directory`; `PM-UNIT::test_assignment_target_directory_failure_is_503`; `PM-DOMAIN::test_eligible_target_unreadable_directory_is_503` | PASS |
| project-management | Owners are reported by display name | A project read reports its owner's display name | `ATG-INT::test_display_names_on_every_owner_reporting_read`; `PM-CONTRACT::test_owner_display_name_precedence_on_project_reads`; `PM-READS::test_project_reads_report_owner_display_name_by_email_name_and_identifier` | PASS |
| project-management | Owners are reported by display name | A person with neither a name nor an email address is reported by identifier | `ATG-INT::test_display_names_on_every_owner_reporting_read`; `PM-CONTRACT::test_owner_display_name_precedence_on_project_reads`; `PM-READS::test_project_reads_report_owner_display_name_by_email_name_and_identifier` | PASS |
| project-management | Owners are reported by display name | A group-owned project reports the group's name | `ATG-INT::test_group_owned_project_absent_from_follow_ups_but_listed_for_oversight`; `PM-CONTRACT::test_owner_group_fields_on_project_read_and_owner_group_filter`; `PM-READS::test_group_owned_project_reports_group_name_and_missing_group_falls_back` | PASS |
| project-management | Owners are reported by display name | A task read reports its owner's display name | `ATG-INT::test_display_names_on_every_owner_reporting_read`; `PM-READS::test_task_reads_carry_owner_display_name_and_ownerless_task_has_none`; `PM-EVENTS::test_task_to_resource_carries_owner_display_name_when_given` | PASS |
| project-management | Owners are reported by display name | Queue, follow-up and overdue entries carry owner display names | `ATG-INT::test_display_names_on_every_owner_reporting_read`; `PM-READS::test_project_reads_report_owner_display_name_by_email_name_and_identifier`; `PM-WORKSPACE::test_follow_ups_carry_owner_display_name`; `PM-WORKSPACE::test_overdue_task_carries_owner_display_name`; `PM-CONTRACT::test_owner_display_name_precedence_on_project_reads` | PASS |
| project-management | Assignment refusals name the failing condition | An inactive target is named in the refusal | `ATG-CONTRACT::test_assign_and_transfer_target_validation_400_exact_messages`; `PM-UNIT::test_admin_assign_invalid_person_target_is_400_naming_condition` | PASS |
| project-management | Assignment refusals name the failing condition | A target without the project-manager role is named in the refusal | `ATG-CONTRACT::test_assign_and_transfer_target_validation_400_exact_messages`; `PM-UNIT::test_admin_assign_invalid_person_target_is_400_naming_condition`; `PM-DOMAIN::test_coverage_guard_rejects_non_pm` | PASS |
| project-management | Assignment refusals name the failing condition | A target outside the project's customer coverage is named in the refusal | `ATG-CONTRACT::test_assign_and_transfer_target_validation_400_exact_messages`; `PM-UNIT::test_admin_assign_invalid_person_target_is_400_naming_condition`; `PM-DOMAIN::test_coverage_guard_rejects_uncovered_target` | PASS |
| project-management | Assignment refusals name the failing condition | A claim outside the caller's coverage is named in the refusal | `PM-UNIT::test_group_member_claiming_without_coverage_is_400_naming_customer`; `ATG-CONTRACT::test_assign_and_transfer_target_validation_400_exact_messages` | PASS |
| project-management | Assignment refusals name the failing condition | A non-member target is named in the group refusal | `ATG-CONTRACT::test_group_admin_assigns_member_and_refusals_name_the_failing_condition`; `ATG-SEC::test_router__group_admin_assign_matrix_and_removed_authority`; `PM-UNIT::test_group_admin_assigning_non_member_is_403_naming_group` | PASS |
| project-management | Assignment refusals name the failing condition | An assignment outside the caller's groups is named in the refusal | `ATG-CONTRACT::test_group_admin_assigns_member_and_refusals_name_the_failing_condition`; `ATG-SEC::test_router__group_admin_assign_matrix_and_removed_authority`; `PM-UNIT::test_group_admin_assigning_outside_groups_is_403_naming_condition` | PASS |
| project-management | Assignment refusals name the failing condition | A transfer by a non-owner names the failing authority | `ATG-SEC::test_router__rule_group_target_pgm_deny_admin_allow_and_task_owner_omitted_deny`; `PM-UNIT::test_non_owner_transfer_is_403_naming_failing_authority` | PASS |
| project-portal | Unassigned queue and assignment actions in the portal | New unassigned project appears in the queue | `PORTAL-Q::lists owner-less projects with customer and creation time, and offers claim to a PM`; `PORTAL-E2E::A member claims a queued project and the row leaves the queue without a reload` | PASS |
| project-portal | Unassigned queue and assignment actions in the portal | Claiming removes the project from the queue live | `PORTAL-Q::claim removes the row without a reload`; `PORTAL-E2E::A member claims a queued project and the row leaves the queue without a reload` | PASS |
| project-portal | Unassigned queue and assignment actions in the portal | Program manager cannot assign outside the oversight scope | `PORTAL-Q::renders a 403 assign refusal as the access-refused variant with reason and correlation id`; `PORTAL-OVER::renders a 403 transfer refusal as the access-refused variant with reason and correlation id and leaves the owner unchanged` | PASS |
| project-portal | Unassigned queue and assignment actions in the portal | Claim is refused when the caller does not cover the project's customer | `PORTAL-GQ::a member claim refused for missing coverage names the customer and keeps the row waiting`; `PORTAL-E2E::A member is offered claim in a group whose members do not cover the project's customer` | PASS |
| project-portal | Unassigned queue and assignment actions in the portal | Read-only caller cannot open the unassigned queue | `PORTAL-Q::refuses the queue to a role without the permit (guard mirrors the API 403)`; `PORTAL-RO::offers no mutating control on any view for a read-only caller` | PASS |
| project-portal | Unassigned queue and assignment actions in the portal | Group admin is offered assign on their group's queue | `PORTAL-GQ::a group admin sees only the administered queues and is offered assign, not transfer`; `PORTAL-E2E::A group admin sees only the queues they administer and is offered assign` | PASS |
| project-portal | Group queues and group assignment in the portal | A member sees their group's queue | `PORTAL-GQ::shows the member's group queue with name, customer, owning group and created date, offers claim, and renders no project detail column`; `PORTAL-E2E::A member sees their group's queue` | PASS |
| project-portal | Group queues and group assignment in the portal | Group admin assigns a queued project to a member and the member sees it in my follow-ups | `PORTAL-GQ::a group admin assigns to an eligible member from the searchable list; the row leaves the view and ownership keys are invalidated`; `PORTAL-E2E::A group admin assigns a queued project to a member and the member sees it in my follow-ups` | PASS |
| project-portal | Group queues and group assignment in the portal | A group admin sees only the queues they administer | `PORTAL-GQ::a group admin sees only the administered queues and is offered assign, not transfer`; `PORTAL-E2E::A group admin sees only the queues they administer and is offered assign` | PASS |
| project-portal | Group queues and group assignment in the portal | A platform admin sees every group's queue | `PORTAL-GQ::a platform admin sees every group's queue with owning group names and both assign and transfer`; `PORTAL-E2E::A platform admin sees every group's queue` | PASS |
| project-portal | Group queues and group assignment in the portal | Other callers see no group queue | `PORTAL-GQ::a caller with no authority sees the access-refused state after the 403 with reason and correlation id and no entries`; `PORTAL-E2E::Other callers see no group queue` | PASS |
| project-portal | Group queues and group assignment in the portal | A member is offered claim in a group whose members do not cover the project's customer | `PORTAL-GQ::a member claim refused for missing coverage names the customer and keeps the row waiting`; `PORTAL-E2E::A member is offered claim in a group whose members do not cover the project's customer` | PASS |
| project-portal | A platform admin assigns a project to a user group from a searchable list | Admin picks a user group from a list for a new project | `PORTAL-Q::offers a platform admin the user-group picker and sends a selected group as targetGroupId`; `PORTAL-E2E::Admin picks a user group from a list for a new project` | PASS |
| project-portal | A platform admin assigns a project to a user group from a searchable list | A group list with no match offers nothing to select | `PORTAL-PICK::shows the empty message and nothing selectable when the search has no match`; `PORTAL-E2E::A group list with no match offers nothing to select` | PASS |
| project-portal | A platform admin assigns a project to a user group from a searchable list | A platform admin reassigns a project from one group to another from the list | `PORTAL-GQ::a platform admin assigns a queued project to another user group from the searchable group list`; `PORTAL-GQ::a platform admin transfers a queued project to a user group from the list`; `PORTAL-E2E::A platform admin reassigns a project from one group to another from the list` | PASS |
| project-portal | Assign, transfer and task transfer choose from searchable lists of eligible people | Assign dialog lists eligible people with their names and groups | `PORTAL-Q::lists eligible people by display name and group name, sends targetOwner and has no typed identifier input`; `PORTAL-PICK::lists eligible people by display name with their group names and sends the selected id as targetOwner`; `PORTAL-E2E::Assign dialog lists eligible people with their names and groups` | PASS |
| project-portal | Assign, transfer and task transfer choose from searchable lists of eligible people | Group admin's assign dialog lists only members of the group | `PORTAL-GQ::a group admin assigns to an eligible member from the searchable list; the row leaves the view and ownership keys are invalidated`; `PORTAL-E2E::Group admin's assign dialog lists only members of the group` | PASS |
| project-portal | Assign, transfer and task transfer choose from searchable lists of eligible people | Transfer from the oversight view lists eligible people | `PORTAL-OVER::offers transfer as a searchable list of eligible people with names and group names and no typed identifier input`; `PORTAL-OVER::transfer-from-oversight succeeds and fires the transfer command with the target` | PASS |
| project-portal | Assign, transfer and task transfer choose from searchable lists of eligible people | Task transfer dialog lists active users with names and groups | `PORTAL-DETAIL::offers a people-only searchable list with names and group names and no typed identifier input, then sends targetOwner`; `PORTAL-E2E::Task transfer dialog lists active users with names and groups` | PASS |
| project-portal | Assign, transfer and task transfer choose from searchable lists of eligible people | A list with no match offers nothing to select | `PORTAL-PICK::shows the empty message and nothing selectable when the search has no match`; `PORTAL-E2E::A list with no match offers nothing to select` | PASS |
| project-portal | Assign, transfer and task transfer choose from searchable lists of eligible people | No dialog accepts a typed user identifier | `PORTAL-PICK::has no field that accepts a typed user or group identifier`; `PORTAL-DETAIL::offers a people-only searchable list with names and group names and no typed identifier input, then sends targetOwner`; `PORTAL-E2E::Assign dialog lists eligible people with their names and groups` | PASS |
| project-portal | Owners are shown by name in the portal | The project detail shows the owner by name | `PORTAL-DETAIL::shows the project owner by display name from the response`; `PORTAL-E2E::The project detail shows the owner by name`; `PORTAL-PM-E2E::owners are shown by display name on the project detail and in my follow-ups` | PASS |
| project-portal | Owners are shown by name in the portal | A person with neither a name nor an email address is shown by identifier | `PORTAL-DETAIL::shows an identifier-only owner by identifier and fabricates no email or name`; `PORTAL-E2E::The project detail shows the owner by name` | PASS |
| project-portal | Owners are shown by name in the portal | The oversight view shows each project's owner by name | `PORTAL-OVER::renders ownerDisplayName for a recorded name, an identifier-only owner and a group-owned project`; `PORTAL-E2E::The oversight view shows each project's owner by name and a group-owned project by group name` | PASS |
| project-portal | Owners are shown by name in the portal | My follow-ups and overdue tasks show owners by name | `PORTAL-FOLLOW::shows owners by display name on follow-up projects and tasks`; `PORTAL-OVER::shows owners by display name from the response, including an identifier-only owner`; `PORTAL-E2E::My follow-ups and overdue tasks show owners by name` | PASS |
| project-portal | Owners are shown by name in the portal | A group-owned project is shown by group name | `PORTAL-DETAIL::a group-owned project shows the owning group by name`; `PORTAL-OVER::renders ownerDisplayName for a recorded name, an identifier-only owner and a group-owned project`; `PORTAL-E2E::The oversight view shows each project's owner by name and a group-owned project by group name` | PASS |
| project-portal | Owners are shown by name in the portal | A new owner is shown by name after an assignment made elsewhere | `PORTAL-E2E::A backend change appears without a reload through the configured live channel`; `PORTAL-GQ::a member's claim removes the row without a reload and invalidates the ownership query family` | PASS |
| project-portal | Assignment refusals say what is wrong in the portal | Claim refused for missing coverage names the customer | `PORTAL-GQ::a member claim refused for missing coverage names the customer and keeps the row waiting`; `PORTAL-E2E::A member is offered claim in a group whose members do not cover the project's customer` | PASS |
| project-portal | Assignment refusals say what is wrong in the portal | Group assign refused for a non-member names the group | `PORTAL-GQ::an assign refusal renders through RefusalNotice, keeps the dialog open and leaves the row in the queue`; `PORTAL-REFUSAL::renders a group-assign refusal message naming the target and the group verbatim`; `PORTAL-E2E::Group assign refused for a non-member names the group` | PASS |
| project-portal | Assignment refusals say what is wrong in the portal | A refused transfer shows that the caller may not transfer | `PORTAL-REFUSAL::renders the message, reason and correlation id, never a bare status`; `PORTAL-E2E::A refused transfer shows that the caller may not transfer` | PASS |
| project-portal | Assignment refusals say what is wrong in the portal | A 403 refusal renders as access refused with reason and correlation id | `PORTAL-REFUSAL::renders a 403 as the access-refused variant with reason and correlation id`; `PORTAL-GQ::a caller with no authority sees the access-refused state after the 403 with reason and correlation id and no entries`; `PORTAL-E2E::A 403 refusal renders as access refused with reason and correlation id` | PASS |
| project-portal | The hosted Project Portal connects to its live channel | The hosted portal shows the live indicator instead of the not-configured banner | `INFRA::the portal runtime config carries the live channel address only when the prop is passed`; `INFRA::the live channel host is the one new connect-src entry: portal only, only when configured, host-limited`; `E2E::The hosted portal shows the live indicator instead of the not-configured banner` | PASS |
| project-portal | The hosted Project Portal connects to its live channel | A backend change appears without a reload in the hosted portal | `PORTAL-E2E::A backend change appears without a reload through the configured live channel`; `E2E::A backend change appears without a reload in the hosted portal` | PASS |
| project-portal | The hosted Project Portal connects to its live channel | The claimant's open My follow-ups view shows the claimed project live | `PORTAL-LIVE::applyEventToCache invalidates the mapped queries`; `E2E::The claimant's open My follow-ups view shows the claimed project live` | PASS |
| project-portal | The hosted Project Portal connects to its live channel | An open project view of a viewer covering the customer shows the new owner live | `PORTAL-E2E::A backend change appears without a reload through the configured live channel`; `E2E::An open project view of a viewer covering the customer shows the new owner live` | PASS |
| project-portal | The hosted Project Portal connects to its live channel | A third-party viewer's open queue refreshes at the delivered fallback | `PORTAL-LIVE::the fallback poll is never faster than 30 s (O-1)`; `PORTAL-LIVE::no AppSync events API key exists anywhere in the portal source`; `E2E::A third-party viewer's open queue refreshes at the delivered fallback` | PASS |
| project-portal | The hosted Project Portal connects to its live channel | The published configuration and loaded code carry no publishing key | `SEC-CONFIG::test_security__runtime_config_and_portal_bundle_carry_no_publishing_key`; `PORTAL-LIVE::no AppSync events API key exists anywhere in the portal source`; `INFRA::neither runtime config carries a publishing key, secret or token`; `E2E::The published configuration and loaded code carry no publishing key` | PASS |
| project-portal | The hosted Project Portal connects to its live channel | A deployment with no channel address keeps the banner and slow refresh | `PORTAL-LIVE::the fallback poll is never faster than 30 s (O-1)`; `INFRA::the portal runtime config carries the live channel address only when the prop is passed`; `E2E::A deployment with no channel address keeps the banner and slow refresh` | PASS |
| studio | The hosted Studio serves the event hub interface on its own address | A dead-letter request from the hosted Studio is answered by the event hub | `INFRA::the hosted Studio forwards the event hub interface on its own address, uncached and with the caller's token`; `E2E::A dead-letter request from the hosted Studio is answered by the event hub` | PASS |
| studio | The hosted Studio serves the event hub interface on its own address | The event hub address in the Studio's configuration is its own origin | `INFRA::the Studio runtime config names the event hub base as its own origin`; `E2E::The event hub address in the Studio's configuration is its own origin` | PASS |
| studio | The hosted Studio serves the event hub interface on its own address | The Studio address does not open the event hub without a sign-in | `INFRA::the hosted Studio forwards the event hub interface on its own address, uncached and with the caller's token`; `E2E::The Studio address does not open the event hub without a sign-in` | PASS |
| studio | The hosted Studio serves the event hub interface on its own address | The event hub is not reachable from the Studio by another origin | `INFRA::the hosted Portal does not forward the event hub, and hosting adds no distribution, policy or firewall`; `E2E::The event hub is not reachable from the Studio by another origin` | PASS |
| studio | The hosted Studio serves the event hub interface on its own address | A redrive command submitted through the Studio address reaches the event hub | `E2E::A redrive command submitted through the Studio address reaches the event hub` | PASS |

## Suites

All commands run from the checkout root on the final tree (HEAD `30cb56bf`, the reconciled
merged tree plus the D-SMOKE smoke-script alignment; no product, contract, infra or test file
differs from `87695195`). Counts are the final observed values; every suite, including the
reconciled main-merged guards and combined module orders, is green.

| Suite | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|
| `uv run pytest packages/py-common/tests -q --cov=packages/py-common/src/galaxy_common` | 738 | 0 | 0 | 18.9s |
| `uv run pytest services/identity-access/tests -q` | 433 | 0 | 0 | 2.8s |
| `uv run pytest tests/contract/test_user_groups.py tests/security/test_user_groups.py -q` | 55 | 0 | 0 | 1.6s |
| `uv run pytest tests/contract/test_assign_through_groups.py -q` | 15 | 0 | 0 | 1.3s |
| `uv run --with schemathesis pytest tests/contract/test_identity_access_contract.py -q` | 43 | 0 | 0 | 71.3s |
| `uv run pytest services/project-management/tests -q` | 1427 | 0 | 0 | 52.3s |
| `uv run --with schemathesis pytest tests/contract/test_project_management_contract.py -q` | 326 | 0 | 0 | 175.6s |
| `uv run --with cedarpy pytest tests/security/test_assign_through_groups.py -q` (alone) | 13 | 0 | 0 | 1.2s |
| `uv run --with cedarpy pytest tests/security/test_pm_assignment_policy.py -q` (alone) | 21 | 0 | 0 | 2.7s |
| `uv run --with cedarpy pytest tests/security/test_user_groups.py -q` (alone) | 20 | 0 | 0 | 2.8s |
| `uv run --with cedarpy pytest tests/security/test_assign_through_groups.py tests/security/test_user_groups.py -q` (both module orders) | 33 | 0 | 0 | 7.9s / 4.2s |
| `uv run --with cedarpy pytest tests/security/test_pm_assignment_policy.py tests/security/test_user_groups.py -q` | 41 | 0 | 0 | 3.6s |
| `uv run --with cedarpy pytest tests/security/test_assign_through_groups.py tests/security/test_pm_assignment_policy.py -q` | 34 | 0 | 0 | 3.2s |
| `uv run pytest tests/integration/test_assign_through_groups.py -q` | 9 | 0 | 0 | 3.6s |
| `uv run pytest tests/integration/test_pm_assignment_target_coverage.py -q` | 13 | 0 | 0 | 1.4s |
| `uv run pytest tests/integration/test_assign_through_groups.py tests/integration/test_pm_assignment_target_coverage.py -q` | 22 | 0 | 0 | 6.7s |
| `uv run pytest tests/security/test_pm_assignment_appsync_auth.py tests/security/test_pm_assignment_gates.py tests/security/test_project_management_security.py tests/security/test_project_reporting_security.py tests/integration/test_pm_assignment_bridge_routing.py tests/integration/test_pm_assignment_local.py -q` (affected PM suites) | 100 | 0 | 0 | 19.1s |
| `uv run --directory infra/lambda/project-management-migrations pytest tests -q` (migration parity) | 17 | 0 | 0 | 0.1s |
| `uv run --directory infra/lambda/migrations pytest tests -q` (migration parity) | 13 | 0 | 0 | 0.1s |
| `uv run pytest tests/repo/test_dsql_migrations.py tests/repo/test_no_fstring_sql.py -q` | 9 | 0 | 0 | 2.9s |
| `npm --prefix packages/api-clients test` (node --test codegen) | 22 | 0 | 0 | 0.1s |
| `npm --prefix packages/ui-kit test` (Vitest) | 147 (14 files) | 0 | 0 | 3.0s |
| `npm --prefix apps/project-portal test` (Vitest) | 290 (21 files) | 0 | 0 | 9.0s |
| `node ~/.npm/_npx/34237da36fc121f3/node_modules/vitest/vitest.mjs run --config <out-of-repo temp config> --coverage --maxWorkers=1` (ephemeral `@vitest/coverage-v8@3.2.7`; D-3) | 290 (21 files) | 0 | 0 | 54.9s |
| `npm --prefix apps/studio test` (Vitest, merged Studio) | 766 (33 files) | 0 | 0 | 16.6s |
| `npm --prefix infra test -- --runInBand` (full stack suite, merged conflicts resolved) | 902 (37 suites) | 0 | 0 | 42.6s |
| `GALAXY_PORTAL_BASE_URL=http://127.0.0.1:4173 npx playwright test tests/e2e/project-assignment.spec.ts tests/e2e/project-portal-pm-workspace.spec.ts` (built portal preview) | 21 | 0 | 10 | 8.3s |
| `GALAXY_PORTAL_BASE_URL=http://127.0.0.1:4173 GALAXY_STUDIO_BASE_URL=http://127.0.0.1:4174 npx playwright test tests/e2e/hosted-live-updates.spec.ts` (built portal + Studio previews) | 12 | 0 | 0 | 33.2s |
| `uv run --with schemathesis pytest tests/contract/test_agent_runtime_and_mcp_gateway.py -q` (main-merged) | 23 | 0 | 0 | 4.7s |
| `uv run pytest tests/contract/test_studio_shell_and_admin.py -q` (main-merged, M-1 reconciled) | 10 | 0 | 0 | 1.8s |
| `uv run pytest tests/contract/test_plan_item_sites.py -q` (main-merged) | 14 | 0 | 0 | 3.1s |
| `uv run pytest tests/security/test_agent_runtime_and_mcp_gateway.py -q` (main-merged) | 30 | 0 | 0 | 17.5s |
| `uv run pytest tests/security/test_studio_shell_and_admin.py -q` (main-merged, M-2 reconciled) | 15 | 0 | 0 | 1.2s |
| `uv run pytest tests/security/test_plan_item_sites.py -q` (main-merged) | 16 | 0 | 0 | 1.0s |
| `uv run --all-packages pytest tests/integration/test_agent_runtime_and_mcp_gateway.py -q` (main-merged) | 39 | 0 | 1 | 7.7s |
| `uv run pytest tests/integration/test_studio_shell_and_admin.py -q` (main-merged) | 9 | 0 | 0 | 1.2s |
| `uv run --all-packages pytest tests/integration/test_plan_item_sites.py -q` (main-merged) | 31 | 0 | 0 | 4.4s |
| `uv run --all-packages pytest tests/integration/test_plan_item_sites.py tests/integration/test_agent_runtime_and_mcp_gateway.py -q` (M-3, forward order) | 70 | 0 | 1 | 10.8s |
| `uv run --all-packages pytest tests/integration/test_agent_runtime_and_mcp_gateway.py tests/integration/test_plan_item_sites.py -q` (M-3, reverse order) | 70 | 0 | 1 | 9.3s |
| `uv run --all-packages pytest tests/integration/test_agent_runtime_and_mcp_gateway.py tests/integration/test_studio_shell_and_admin.py tests/integration/test_plan_item_sites.py -q` (all three, both orders) | 79 | 0 | 1 | 10.2s / 17.9s |
| `uv run --with schemathesis pytest tests/contract/test_agent_runtime_and_mcp_gateway.py tests/contract/test_studio_shell_and_admin.py tests/contract/test_plan_item_sites.py -q` (all three) | 47 | 0 | 0 | 6.2s |
| `uv run pytest tests/security/test_agent_runtime_and_mcp_gateway.py tests/security/test_studio_shell_and_admin.py tests/security/test_plan_item_sites.py -q` (all three) | 61 | 0 | 0 | 11.8s |
| `uv run python tests/security/secret_scan_gate.py` | SKIP | — | — | — |
| `npx openspec validate assign-projects-through-user-groups --strict` | valid | — | — | — |

Notes:
- **Merged tree.** HEAD `2f2a4f62` merges `origin/main`; the only commits beyond `5db599db`
  are the roadmap write-grant docs. `5db599db` merged `origin/main` `751ad4cc`
  (bind-plan-items-to-their-site, harden-studio-shell-and-admin, publish-step-events fix,
  add-agent-runtime-and-mcp-gateway), resolving the two conflicts in
  `infra/lib/web-hosting-stack.ts` and `infra/test/web-hosting-stack.test.ts` keeping both
  features (`eventHub` and `modelRegistry` prefix/pick/runtime keys, the Portal live-channel
  props/CSP host, `eventHubApiEndpoint`/`portalLiveChannelUrl`), and `infra/bin/galaxy.ts`
  carries modelRegistry + eventHubApiEndpoint + portalLiveChannelUrl + AgentRuntimeStack. The
  three test files reconciled in this run are `tests/contract/test_studio_shell_and_admin.py`,
  `tests/security/test_studio_shell_and_admin.py` and
  `tests/integration/test_plan_item_sites.py` (plus this report); `git diff` for
  `tests/integration/test_agent_runtime_and_mcp_gateway.py` is empty.
  `npm --prefix infra test -- --runInBand` is 902/902 in 37 suites.
- **This change's suites.** All green on the merged tree: py-common 738 (94%), identity-access
  433 (93%), project-management 1427 (92%), Schemathesis identity 43 and PM 326,
  user-group/ATG contracts 55 + 15, Cedarpy security 13 + 21 + 20 (both orders 33/33,
  policy+user_groups 41, assign+policy 34), integration 9 + 13 + combined 22, affected PM
  suites 100, migration parity 17 + 13, api-clients 22, ui-kit 147, portal Vitest 290 with
  ephemeral coverage 290 at 89.3%, merged Studio Vitest 766, infra Jest 902, Playwright
  project-assignment 21 passed / 10 gated skips and hosted-live-updates 12 passed.
  `npx openspec validate ... --strict` valid; the 136-row traceability matrix is unchanged
  (0 unmapped, 0 failing rows, 0 bad test refs; regenerated against the current spec deltas).
- **Main-merged suites reconciled (M-1, M-2, M-3 fixed and verified).** Studio shell/admin
  contract 10/10 and security 15/15 pass; plan-item-sites and agent-runtime integration pass
  together in both orders (70 passed / 1 skipped; all three with studio integration 79 passed
  / 1 skipped), each alone (plan 31; agent 39 passed / 1 skipped), all three contract suites
  together 47 passed, all three security suites together 61 passed. Full moves and why are
  listed under "Merged-tree reconciliation"; no live security check was removed or weakened.
- `uv run --all-packages` is required for `tests/integration/test_plan_item_sites.py` (and
  `test_manual_task_local.py`) to resolve `aws-durable-execution-sdk-python-testing`, a dev
  dependency of the `orchestration` workspace member; the documented `uv run pytest` command
  alone cannot import it in the root venv. Recorded as an invocation note, not a failure of
  the suite.
- `uv run python tests/security/secret_scan_gate.py` exits **2** with
  `could not load the Langfuse secret: LoginRefreshRequired` (needs an active `aws-toolkit`
  session and Langfuse reachability). Recorded as **SKIP**; the local static no-publishing-key
  check is in `tests/security/test_assign_through_groups.py`, the infra hosting tests, and the
  hosted-live e2e's scan of the Portal runtime config and loaded scripts.
- Playwright runs used the built previews (`vite preview --host 127.0.0.1`: Portal 4173,
  Studio 4174); the 10 skipped in the delivered run are the credential-gated
  `tests/e2e/project-portal-pm-workspace.spec.ts` tests (deploy-stage operator gate).
- Portal coverage (D-3): provider `@vitest/coverage-v8@3.2.7` loaded from the npm exec cache
  through a temporary out-of-repo Vitest config; no manifest or lockfile was touched.
- No test submitted a product order; no live dev suite or cloud-marked test was run; no AWS
  call was made from the local suites; `uv run pytest tests/integration/test_project_management_dev.py`
  was never run.

## Coverage

Line coverage on changed packages (threshold ≥ 80% lines), re-measured on the merged tree.
Python figures are from `pytest --cov=<package>` over the package's unit suite plus the
contract/security/integration suites that exercise it.

| Package | Lines % | Notes |
|---|---|---|
| `packages/py-common` | **94%** (4049 stmts, 243 miss) | 738 passed in 18.9s; `directory.py` 100% (shared helper API, display-name precedence, zero-query empty, escape_like), `policy.py` 91% (opt-in `memberGroups`/`targetUserGroups`, reserved keys, fail-closed); merged main added source modules, lowering the package total from 95% to 94% but still ≥ 80%. |
| `services/identity-access` | **93%** (1963 stmts, 139 miss; 92% unit only) | 433 unit + 55 user-group contract/security tests: `groups.py` 97% (409 guard, bounded message, warning log, metric), `project_management_client.py` 92% (SSM allowlist, bounded read, closed parsing), `config.py` 100%, `users.py` 89% (displayName/userGroups), `group_members.py` 96%, `group_authority.py` 97%. |
| `services/project-management` | **92%** (9051 stmts, 734 miss) | 1427 unit + 22 integration: `assignment.py` 89%, `domain/assignment.py` 93%, `domain/__init__.py` 98%, `events.py` 100% (the D-1 fix fully exercised), `reads.py` 93%, `repository.py` 93%, `workspace.py` 81%, `writes.py` 87%, `router.py` 77% on this subset (82% when the Schemathesis contract suite is included); package total 92% ≥ 80%. |
| `apps/project-portal` | **89.3%** (lines; 81.55% branches, 90.18% functions) | Measured with the ephemeral `@vitest/coverage-v8@3.2.7` (v8, `--maxWorkers=1`; 290/290 tests, 54.9s). Changed source files (lines %): `components/EligibleTargetDialog.tsx` 99.3, `components/RefusalNotice.tsx` 100, `hooks/queries.ts` 94.2, `lib/api/errors.ts` 93.2, `lib/events/invalidation.ts` 99.09, `router.tsx` 100, `routes/FollowUpsView.tsx` 99.04, `routes/GroupQueueView.tsx` 99.06, `routes/OverdueView.tsx` 100, `routes/OversightView.tsx` 95.86, `routes/ProjectDetailView.tsx` 96.4, `routes/QueueView.tsx` 96.81, `routes/RootLayout.tsx` 98.41 — every changed file ≥ 80%. No manifest or lockfile changed. |
| `packages/api-clients` | **n/a** (generated type-only output) | 22 codegen assertions pass (`npm --prefix packages/api-clients test`); regenerated clients are declarations, no executable lines. |
| `packages/ui-kit` | **n/a** (unchanged package) | 147 Vitest tests pass (14 files, 3.0s); no coverage threshold configured for the shared library run. |
| `apps/studio` | **n/a** (changed by main merge, not by this change) | Merged Studio Vitest 766/766 (33 files, 16.6s); full infra Jest 902/902 (37 suites, 42.6s) covers the hosting/CSP/ADV-4 assertions after conflict resolution. No coverage threshold configured for stacks. |

## Operational evidence

No load generator or live dev environment measurement ran in this test stage (dev release is
deploy-stage task 13.1/13.2; live latency/throughput is recorded there). The deterministic
checks below stand in for the correctness side of the budgets; all local suites complete in
minutes (project-management unit suite 89.0s, Schemathesis PM contract 505.6s, hosted-live
Playwright 35.5s).

**Hosted live channel and Studio forwarding (task 11.1, mocked preview).**
`tests/e2e/hosted-live-updates.spec.ts` drives the built Portal and Studio previews with the
hosting stack's exact response-header CSP injected per document. Portal: the runtime config
carries the `wss://<host>/event/realtime` public identifier (no key/token query, no key in
config or loaded scripts), the live indicator reaches `connected` with no stale banner, the
session and open project channels are subscribed, a milestone state-change event updates the
open status view without a reload, a claim/assignment event updates the claimant's follow-ups
and a covered viewer's open project view without a reload, a third-party unassigned-queue row
is not delivered live and is removed only by the ≤ 30 s fallback poll (a fresh
`GET /unassignedQueue` after the poll), and a deployment with no channel address shows the
`not-configured` banner, opens zero WebSocket connections and re-reads sites/milestones at the
fallback; a cross-origin fetch is blocked by the CSP `connect-src` (only the Portal origin,
sign-in, documents host and — when configured — the exact live host are permitted). Studio:
`VITE_EVENT_HUB_API_BASE_URL` is `/`; the dead-letter list/detail/redrive requests are issued
to the Studio's own origin only (plus the mocked sign-in), carry `Authorization: Bearer
<token>`, the list/inspect/redrive responses render unchanged, an unsigned request receives
the event hub's 401 TMF `Error` with zero app requests while signed out, another event-hub
origin is blocked by the Studio CSP `connect-src` (violation `connect-src
https://event-hub-other.example/...`), and the redrive POST carries an `Idempotency-Key` and
no body with a same-key repeat returning the original `RedriveResult` (one replay, no second
copy). The live CloudFront forwarding/caching behavior is pinned by `infra/test/web-hosting-stack.test.ts`
and runs live in deploy stage 13.2.

**Bounded work, timeouts, retries and recovery.**
- Guard read: connect 1 s / total 10 s, 256 KiB response cap, no redirects, no retries; every
  failure (401/403/404/500, timeout, connection error, redirect, malformed body, missing
  `X-Total-Count`, oversize body) maps to 503 `The project-management service is unreachable;
  the user group was not deleted` with exactly one request and no redirect follow —
  `UG-CONTRACT::test_delete_group_guard_read_failures_are_503_and_delete_nothing`.
- SSM base-URL allowlist (ADV-3): `http://`, another host, port, userinfo, path, query,
  fragment, non-URL, empty string and missing env each → 503 `The policy configuration is
  unavailable` with zero requests, zero `Authorization` headers, nothing deleted and the value
  never logged (`UG-CONTRACT::test_delete_group_guard_refuses_malformed_ssm_value_with_no_request_no_token`,
  `UG-CONTRACT::test_delete_group_guard_refuses_missing_env_and_ssm_read_error_without_request`,
  `UG-SEC::test_delete_guard_malformed_ssm_value_never_logged_and_sends_no_token`,
  `ATG-SEC::test_security__deletion_guard_409_503_nothing_deleted_and_ssm_base_url_validation`).
- Rejected SSM value not cached: restore the valid value and the same refusal key executes the
  delete (204) — same tests plus `UG-CONTRACT::test_delete_group_guard_empty_result_runs_delivered_delete_with_forwarded_headers`.
- OCC / conditional updates: six ownership transitions plus stale-previous pair → 409
  `StateConflict`; two-claim race yields one winner/one 409; stale claim matches zero rows —
  `PM-DOMAIN::test_transition_none_to_group, test_transition_group_to_group,
  test_transition_group_to_person, test_transition_person_to_group,
  test_transition_none_to_person, test_transition_stale_previous_pair_is_state_conflict,
  test_two_claim_race_yields_exactly_one_winner_and_one_history_row,
  test_stale_claim_on_owned_project_matches_zero_rows`.
- Idempotency: missing key → 400 `MissingIdempotencyKey`; replay returns the stored status/body
  with one history row and one event; a refused command does not consume its key (retry after
  the member is added succeeds with one history row and one event) —
  `ATG-CONTRACT::test_command_idempotency_key_required_replay_and_refused_key_reusable`,
  `PM-UNIT::test_refused_command_does_not_consume_its_key_and_retry_succeeds`,
  `PM-UNIT::test_idempotent_replay_returns_the_original_body_without_second_write`.
- Duplicate delivery: rule publish failure stays fail-safe; double redelivery is a no-op —
  `PM-DOMAIN::test_rule_assignment_publish_failure_stays_fail_safe`,
  `PM-CREATE::test_double_redelivery_is_a_no_op`.

**Invalid and unauthorized requests.**
- Every refusal is a TMF `Error` (`code`/`reason`/`message`/`status` subset) with
  `X-Correlation-Id` and no data: 400 `InvalidInput`/`InvalidTarget`/`MissingIdempotencyKey`,
  401 `MissingToken`, 403 `Forbidden`, 404 `NotFound`, 409
  `ProjectClosed`/`AlreadyClaimed`/`StateConflict`/`GroupOwnsProjects`, 503
  `PolicyServiceUnavailable`/`ServiceUnavailable` —
  `ATG-CONTRACT::*` (15 tests) and `ATG-SEC::*` (13 tests) assert the TMF key subset and the
  correlation header on every refusal; no test asserts 200 under a policy deny.
- Unauthenticated: `GET /groupQueue`, `GET /assignmentTarget` and `claim`/`assign`/`transfer`
  → 401 no data — `ATG-CONTRACT::test_group_queue_401_400_and_policy_fail_closed_shapes`,
  `ATG-CONTRACT::test_claim_of_person_owned_project_is_409_already_claimed_and_unauthenticated_401`,
  `PM-CONTRACT::test_new_operations_require_authentication`.
- Claim vs assignment permit separation (m-5834): plain member's assign/transfer on a
  group-owned row → 403 generic, owner unchanged, no history/outbox/event, while member claim
  and group-admin assign allow — `ATG-SEC::test_router__plain_member_assign_or_transfer_group_owned_is_403_generic`,
  `ATG-SEC::test_policy__group_queue_claim_and_assign_matrix`.
- ISS-1 / ADV-1 / ADV-7: non-member covering PM and non-member group admin claiming a
  group-owned project → 403 with `Caller is not a member of the user group that owns project
  '<id>'`, no group name or id, owner unchanged, no history/outbox/event —
  `ATG-SEC::test_router__claim_group_owned_member_allows_and_non_member_covering_pm_denies`,
  `ATG-CONTRACT::test_claim_group_owned_project_member_200_non_member_403_without_group_name`,
  `ATG-INT::test_non_member_covering_pm_claim_is_403_and_project_stays_in_group_queue`.
- No existence oracle: group queue named other/unknown both 403 identical; group admin
  unknown/other both 403 before load — `ATG-CONTRACT::test_group_queue_group_id_filter_and_outsider_403_no_oracle`,
  `ATG-SEC::test_router__group_queue_read_routes_and_direct_project_read_still_403`,
  `UG-SEC::test_delete_guard_non_admin_and_unknown_group_refused_before_any_guard_request`.
- Queue read grants no project access: member reads the queue then the direct project read of
  an out-of-coverage customer stays 403 with no data —
  `ATG-SEC::test_router__group_queue_read_routes_and_direct_project_read_still_403`.
- Search escaping: `%`, `_`, `\` matched literally through the shared `escape_like`; labeled
  users never matched by identifier — `ATG-CONTRACT::test_assignment_target_one_of_scope_kind_and_search_validation`,
  `PM-UNIT::test_assignment_target_search_escapes_like_metacharacters`,
  `PM-DOMAIN::test_eligible_target_search_escapes_percent_underscore_and_backslash`.
- Refusals publish nothing and write no audit row: asserted in `ATG-SEC::*` and
  `UG-SEC::test_delete_guard_409_and_503_delete_nothing_write_no_audit_and_emit_metric`.

**Fail-closed outages.** Policy outage → 503 `PolicyServiceUnavailable`; directory failure →
503 `ServiceUnavailable` with the match message; both leave state unchanged and publish
nothing — `ATG-SEC::test_router__outages_fail_closed_503_and_refusals_publish_no_event`,
`ATG-CONTRACT::test_assignment_target_404_unknown_scope_403_non_assigner_and_503_directory`,
`PM-UNIT::test_group_queue_directory_failure_is_503`,
`IA-UNIT-G::test_delete_group_guard_unreachable_is_503_nothing_deleted_and_key_reusable`.

**Deletion guard outcomes.** 200 empty → 204 (children and group deleted, one
`userGroup.delete` audit row); non-empty → 409 naming the project (group/children intact, no
audit row, key reusable); 503 → nothing deleted, key reusable; 409 emits exactly one
`group_deletion_blocked` metric — `UG-CONTRACT::test_delete_group_guard_empty_result_runs_delivered_delete_with_forwarded_headers`,
`UG-CONTRACT::test_delete_group_owning_projects_is_409_group_owns_projects`,
`UG-SEC::test_delete_guard_409_and_503_delete_nothing_write_no_audit_and_emit_metric`.

**Live/hosting.** The hosted Portal/Studio live-channel and forwarding legs are task 11.1
(after the 10.1 `infra/bin/galaxy.ts` turn); recordable evidence now is the infra stack tests
(`INFRA`, 237 passed) and the mocked browser live leg
(`PORTAL-E2E::A backend change appears without a reload through the configured live channel`)
— no deployed-environment evidence was collected here.

## Merged-tree reconciliation (M-1, M-2, M-3) — verified on HEAD `2f2a4f62`, re-verified on HEAD `87695195`

Under the coordinator's grant (roadmap row 33 `Writes` on main: the three main-merged test
files plus this report; `tests/integration/test_agent_runtime_and_mcp_gateway.py` not granted),
the three main-merged guards were reconciled to the merged tree. Every moved/changed assertion
and why:

- **M-1 — `tests/contract/test_studio_shell_and_admin.py` (contract digest guard; 10/10 pass).**
  * `CONTRACT_DIGESTS["openapi/identity-access.yaml"]` moved from `d7dd017a…` (pre-merge main)
    to `d3189f03…` (current merged identity-access 1.4.0). Why: the digest map is the
    current-tree sync check for the Studio-consumed contracts; after the merge this branch's
    additive contract 1.4.0 is the current tree. The model-registry and
    `asyncapi/model-registry.yaml` digests are unchanged.
  * `_branch_base()` (merge-base of HEAD with origin/main) was replaced by the Studio change's
    fixed range `STUDIO_CHANGE_BASE = 896ec001…` / `STUDIO_CHANGE_HEAD = 9ee9e47d…` and
    `_studio_change_range()`. The no-contract-delta assertion moved from
    `git diff --name-only <branch-base> -- contracts` to `git diff --name-only <base> <head> --
    contracts == []`. Why: comparing HEAD against origin/main wrongly charged this branch's
    legitimate additive contracts to the Studio admin change; the fixed range proves what the
    Studio admin change itself did and cannot be broken by later merged features (the pattern
    the security file already uses). The current-tree untracked-contracts assertion is retained
    (now worded "untracked contracts in the working tree"); `CONTRACT_FILE_COUNT == 36`, the
    model-registry/asyncapi digest checks and the generated-clients sync test are unchanged.
- **M-2 — `tests/security/test_studio_shell_and_admin.py` (infra source guard; 15/15 pass).**
  * The Studio-admin-only proof `_added_lines(...)` (fixed range `896ec001..9ee9e47d`) is
    unchanged and was not widened: web-hosting-stack additions must be modelRegistry/
    `VITE_MODEL_REGISTRY_API_BASE_URL` lines (with the forbidden IAM/secret/resource/connect
    regex), model-registry-stack only `apiEndpoint` lines, galaxy.ts only modelRegistry lines,
    and seed only the admin-system-role additions with banned calls.
  * The stale literal positives `connect: [signIn, documents]` and
    `runtimeConfig(baseConfig), webAclArn`, and the two stale single-line `apis: pick(...)`
    list assertions, were replaced by current-tree live checks: exact
    `` `connect-src 'self' ${props.connect.join(' ')}` ``; only one literal connect array
    (`connect: [signIn]`); Portal `connect: portalConnect` from
    `const portalConnect = [signIn, documents];` with exactly one
    `portalConnect.push(`wss://${Fn.select(2, Fn.split('/', liveChannelUrl))}`)` guarded by
    `liveChannelUrl !== undefined` and no wildcard; exact Studio/Portal API pick lists
    (Studio: identityAccess, orchestration, productOrdering, productCatalog, serviceCatalog,
    eventHub, modelRegistry; Portal: projectManagement, identityAccess, productOrdering); and
    exact runtime-config keys (Studio: VITE_EVENT_HUB_API_BASE_URL,
    VITE_IDENTITY_ACCESS_API_BASE_URL, VITE_MODEL_REGISTRY_API_BASE_URL and no live-socket key;
    Portal: baseConfig plus exactly the guarded VITE_APPSYNC_EVENTS_URL). Why: the merged
    hosting stack now carries this change's live-channel/eventHub lines alongside the Studio
    admin's modelRegistry lines; the checks keep proving exact connect-src, one `wss://` host,
    no extra origin/IAM/secret/resource and no publishing key on the current tree.
  * Added live current-tree negative assertions: `apiKey`, `APPSYNC_API_KEY`, `events-api-key`
    and `SecretValue` absent from the hosting stack; no `iam.Role`/`iam.User`,
    `secretsmanager`, `ssm`, `sqs` or `lambda` constructs; one each of `s3.Bucket`,
    `cloudfront.Distribution`, `cloudfront.ResponseHeadersPolicy` and `cloudfront.Function`
    (the shared WebApp construct), with only WAF `iam.PolicyStatement` statements.
- **M-3 — `tests/integration/test_plan_item_sites.py` (collection-time env mutation).**
  * Added `_ENV_BEFORE_HARNESS_IMPORTS = dict(os.environ)` before the harness imports; after
    the harness imports and the `SimulatorHarness` constructor, captured the harness-default
    delta `_HARNESS_ENV` and restored the shared process environment immediately, so collecting
    this module mutates nothing process-wide. Previously the import popped
    `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY` when `"testing"` and left the
    orchestration_wsgi/fulfillment_simulator_wsgi `setdefault` env in place, polluting the
    agent-runtime suite (`AuthenticationError: InvalidToken`, 22 failures).
  * Added a module-scoped autouse `_harness_environment` fixture that re-applies `_HARNESS_ENV`
    for this module's tests and restores the caller's environment afterwards, and made
    `_moto_tables_and_credentials` depend on it. Removed the import-time AWS credential pop
    loop; the existing moto fixture keeps saving/setting/restoring AWS credentials for this
    module's tests. No test or assertion changed;
    `tests/integration/test_agent_runtime_and_mcp_gateway.py` has empty git diff.
- **Verification on final HEAD `2f2a4f62`.** `uv run pytest
  tests/contract/test_studio_shell_and_admin.py -q` -> 10 passed; `uv run pytest
  tests/security/test_studio_shell_and_admin.py -q` -> 15 passed; `uv run --all-packages
  pytest tests/integration/test_plan_item_sites.py tests/integration/test_agent_runtime_and_mcp_gateway.py -q`
  -> 70 passed, 1 skipped and reverse order -> 70 passed, 1 skipped; each alone -> plan 31,
  agent 39 passed / 1 skipped; all three integration files together in both orders -> 79
  passed, 1 skipped; all three contract files (with Schemathesis on the agent-runtime suite)
  -> 47 passed; all three security files -> 61 passed. This change's suites remain green:
  py-common 738 (94%), identity-access 433 (93%), project-management 1427 (92%),
  Schemathesis identity 43 and PM 326, user-group/ATG contracts 70, Cedarpy security 33/33
  both orders + 41 + 34, integration 22, affected PM suites 100, migration parity 17 + 13,
  api-clients 22, ui-kit 147, portal 290 (ephemeral coverage 89.3%), Studio 766, infra 902
  (37 suites), Playwright project-assignment 21 passed / 10 skipped and hosted-live-updates
  12 passed; `npx openspec validate ... --strict` valid; matrix 136 rows all PASS, 0 unmapped,
  0 bad test refs. M-1/M-2/M-3 are fixed and verified; no live security check was removed or
  weakened (both reviews to confirm); D-6 advisory remains open; deploy 13.1–13.2 pending.
- **Re-run on HEAD `87695195` (merge of origin/main `c4c716df`).** `git diff --name-only
  6851193a 87695195` lists only `docs/roadmap/full-platform.md`, the factory records
  (`deploy-report.md`, `log.md`, `review-code.md`, `review-security.md`) and board messages —
  no product, test, contract or infra file differs, so M-1/M-2/M-3 remain fixed. Fresh counts
  on this tree: py-common 738, identity-access 433, project-management 1427, user-group/ATG
  contracts 70, Cedarpy 33/33 both orders + 41 + 34, Schemathesis identity 43 and PM 326,
  integration 22, affected PM suites 100, migration parity 17 + 13, Studio shell/admin
  contract 10 and security 15, plan-item-sites + agent-runtime 70 passed / 1 skipped in both
  orders (all three integration files 79 passed / 1 skipped), all three contract files 47
  passed, all three security files 61 passed, api-clients 22, ui-kit 147, Portal 290, Studio
  766, infra Jest 902 (37 suites), Playwright project-assignment 21 passed / 10 skipped and
  hosted-live-updates 12 passed; `npx openspec validate ... --strict` valid; matrix 136 rows
  all PASS, 0 unmapped, 0 bad test refs. Implementation digest
  `bba2b8b2913dfcb9d5d4c2270a3ec711ddaf5fd53566d298f5095a7aaaf5d1e9`; Run line now names
  `87695195` (CR-10 nit corrected).
- **Re-run on HEAD `30cb56bf` (D-SMOKE-1/D-SMOKE-2 fix).** `git diff --name-only
  a06da478..HEAD` lists only `scripts/smoke_assign_through_groups.py`, the factory records
  (`deploy-report.md`, `log.md`, `tasks.md`) and new board messages — no product, contract,
  test or infra file differs, so all prior fixes and M-1/M-2/M-3 remain valid. Offline
  self-checks on this tree: `uv run python scripts/smoke_assign_through_groups.py --self-check`
  23 PASS exit 0; `uv run python scripts/seed_pm_assignment_and_checklists.py --self-check`
  45 PASS exit 0 (the live smoke 30 PASS exit 0 against dev `a06da478` is evidence in
  `deploy-report.md`, not re-run here). Fresh counts: py-common 738, identity-access 433,
  project-management 1427, user-group/ATG contracts 70, Cedarpy 33/33 both orders + 41 + 34,
  Schemathesis identity 43 and PM 326, integration 22, affected PM suites 100, migration
  parity 17 + 13, Studio shell/admin contract 10 and security 15, plan-item-sites +
  agent-runtime 70 passed / 1 skipped in both orders (all three integration files 79 passed /
  1 skipped; all three contract files 47 passed; all three security files 61 passed),
  api-clients 22, ui-kit 147, Portal 290, Studio 766, infra Jest 902 (37 suites);
  `npx openspec validate ... --strict` valid; matrix 136 rows all PASS, 0 unmapped, 0 bad
  test refs. Implementation digest
  `aeee478df93ad16848a72f70025c5361b961167be7675fd50c6697e000c7619c`; Run line names
  `30cb56bf`. No defects changed; D-6 advisory remains, deploy 13.1–13.2 pending.

## Security-review finding F-1 — test-order isolation fixed (m-6066)

- **F-1 (major, verification only, board challenge m-6066 — fixed, awaiting raiser
  verification).** `uv run --with cedarpy pytest tests/security/test_assign_through_groups.py
  tests/security/test_user_groups.py -q` failed 14 of 20 tests in `test_user_groups.py` with
  HTTP 500: the new module's autouse fixture held `IDEMPOTENCY_TABLE_NAME=galaxy-idempotency-pm-contract`
  for the module and its deletion-guard test drove the identity-access handler under that env,
  so that handler's process-wide `IdempotencyGateway` cached a persistence layer bound to the
  project-management table; `test_user_groups.py`'s moto mock creates only
  `galaxy-idempotency-contract`, so its 14 idempotent calls hit a missing table
  (`ResourceNotFoundException` -> 500). Fix (test code only in
  `tests/security/test_assign_through_groups.py`; `tests/security/test_user_groups.py`
  untouched, no delivered assertion changed): the deletion-guard leg now runs under
  `_identity_idempotency_env()` pinning `IDEMPOTENCY_TABLE_NAME=galaxy-idempotency-contract`
  (the table this module's moto fixture also creates), so the identity-access handler binds to
  its own table for the rest of the process. Verified in both orders and alone: assign +
  user_groups 33/33; user_groups + assign 33/33; 13/13 and 20/20 alone; policy + user_groups
  41/41; assign + policy 34/34.
- **CR-2 (advisory, review-code) — corrected in this report.** Row 185 now cites the delivered
  `PM-WRITES::test_create_task_without_owner_defaults_to_project_manager`; row 190 cites the
  delivered `PM-WRITES::test_patch_task_owner_change_records_action_and_publishes_assignment_event`
  with the duplicate removed; the Run line names `898f048a` (the tree with task 11.1's
  hosted-live spec) plus this working-tree fix, and the digest is the current tree's.

## Final run — task 10.1 and task 11.1 (HEAD `b9517eb2`)

- **Task 10.1 recorded and verified (m-6035).** Commit `a18bb009` (merged with `origin/main`
  into `b9517eb2`) adds exactly the two additive `WebHostingStack` lines in
  `infra/bin/galaxy.ts` (`eventHubApiEndpoint: eventHub.apiEndpoint,`,
  `portalLiveChannelUrl: portalEvents.eventsRealtimeEndpoint,`) and the 15-line wiring test in
  `infra/test/web-hosting-stack.test.ts`. `git show --stat` confirms the two-file diff
  (galaxy.ts +2, test +15); targeted hosting/events suites 51/51 pass; typecheck exit 0;
  synth clean (cdk-nag, no new suppression); full infra Jest 849/849 (36 suites). Board
  thread m-6035 is acked and answered.
- **Task 11.1 local part complete.** `tests/e2e/hosted-live-updates.spec.ts` has 12 named
  tests mapping the 7 Portal live-channel scenarios and the 5 Studio event-hub-forwarding
  scenarios; 12/12 passed against the built previews (`vite preview --host 127.0.0.1`: Portal
  4173, Studio 4174) in 35.5s, and 12/12 skipped cleanly without `GALAXY_PORTAL_BASE_URL` /
  `GALAXY_STUDIO_BASE_URL`. The delivered `project-assignment.spec.ts` (21) and the
  credential-gated `project-portal-pm-workspace.spec.ts` (10 skipped) pass against the
  preview. The full suites were re-run on the post-10.1 tree: py-common 738 (95%),
  identity-access 433 (93%), project-management 1427, Schemathesis PM contract 326 and
  identity contract 43, ATG/user-group contract 70, Cedarpy security 34, integration 9 + 13
  + combined 22, affected PM suites 88/1 skipped, migration parity 13, infra 849 (36 suites),
  api-clients 22, ui-kit 147, portal Vitest 290, ephemeral portal coverage 290 at 89.3% lines
  (every changed portal file ≥ 80%, manifests untouched), repository `secret_scan_gate.py`
  SKIP (exit 2, AWS login required). `npx openspec validate ... --strict` valid; traceability
  matrix 136 rows, all PASS, 0 unmapped, 0 bad test refs.
- **D-6 (minor, advisory, pre-existing — owner frontend-developer, board red-flag m-6050).**
  The built Studio CSS omits ui-kit Tailwind utilities so the ui-kit `ConfirmAction` dialog
  used by the Studio dead-letter Redrive renders outside the viewport (pointer clicks fail;
  keyboard focus + Enter works). Not introduced by this change (`apps/studio` is frozen by
  the design and the task allows writes only to the hosted-live spec and this report); the
  hosted-live redrive test activates the confirm via keyboard and the defect is recorded in
  the Defects table and Pending items for the owner.

## Cycle-2 re-test on the final files (HEAD `f75c5d13`)

The final commit `f75c5d13` carries the ADR-0055 renumber, the D-1 backend fix, the D-2/D-4
test corrections and the portal coverage record. Re-ran every task-verify suite on that
checkout:

- **D-1 / D-2 / D-3 / D-4 remain fixed and verified** (details in the cycle-1 section below):
  integration `test_assign_through_groups.py` 9/9 and `test_pm_assignment_target_coverage.py`
  13/13 (combined 22/22), project-management unit 1427/1427, PM contract (Schemathesis)
  326/326, identity-access contract (Schemathesis) 43/43, user-group contract/security +
  ATG contract 70/70, affected PM integration/security suites 88 passed / 1 skipped, portal
  Vitest 290/290 at **89.3%** lines with every changed portal file ≥ 80%, py-common 738/738
  at 95%, identity-access 433/433 at 93% (with user-group suites), project-management at 92%.
- **D-5 (minor, test-engineer — found and fixed in cycle 2, verified).** The new
  `tests/security/test_assign_through_groups.py` module fixture did not pin
  `IDEMPOTENCY_TABLE_NAME`, so its first idempotent router call bound the shared
  `IdempotencyGateway` persistence layer to the table `identity_wsgi`'s import-time
  `setdefault` published (`galaxy-idempotency-contract`); the next module's moto mock created
  only `galaxy-idempotency-pm-contract`, giving 8 `ResourceNotFoundException` 500s in
  `test_pm_assignment_policy.py` when both files ran in one pytest session. Fixed by wrapping
  the module fixture's `mock_aws()` in the already-imported `idempotency_table_env()` (no
  assertion changed). Verified: each file alone (21 and 13 pass) and the combined command
  (34 pass).
- **ADR-0055 renumber review threads (m-5972, m-5974, m-5990).** Migration parity suite
  13/13 passed; the packaged `0022` SQL is byte-identical to the service copy and no
  `0053` remains in any migration SQL; `packages/api-clients` codegen re-run is idempotent
  with empty diff and 22/22 tests pass; the renumber-affected py-common/PM/identity tests
  pass (738 / 1427 / 27).
- **No regressions**: infra stack suite 848/848 (36 suites), api-clients 22/22, Playwright
  e2e 21 passed / 10 gated skips against the built preview (31 gated skips without
  `GALAXY_PORTAL_BASE_URL`), `npx openspec validate assign-projects-through-user-groups
  --strict` valid, traceability matrix 136 rows / 0 unmapped / 0 bad test refs.

## Re-test cycle (D-1, D-2, D-3, D-4)

- **D-1 (blocker, backend-developer, board m-5932 — fixed, verified and closed by the
  raiser).** Backend stringified the group-owner ids at the resource/event boundaries
  (`_id_text` in `events.py`, `domain/assignment.py`, `assignment.py`) and added unit tests
  with `uuid.UUID` values (`services/project-management` 1427 passed). Verified here: the
  five previously failing legs of `tests/integration/test_assign_through_groups.py` now pass
  (9 passed, 0 failed; no 500/`TypeError: Object of type UUID is not JSON serializable` left);
  ATG contract 15 passed; ATG security 13 passed; affected PM suites 88 passed / 1 skipped.
- **D-2 (major, board m-5935 — fixed, verified and closed by the raiser).** The coordinator
  extended row 33 `Writes`; only line 472 of
  `tests/integration/test_pm_assignment_target_coverage.py` changed:
  `history[0]["actor_user_id"] == "r0000000-0000-4000-8000-000000000001"` (the seeded
  priority-1 rule id; `git diff` is one line). All 13 tests pass; every other delivered
  assertion in the file is exact and unchanged.
- **D-4 (minor, test-side, reported by backend-developer in board m-5939 — fixed and
  verified).** Four assertions in `tests/integration/test_assign_through_groups.py` were
  corrected without weakening: the seeded project writes no create event, so the assignment
  outbox count is exactly 1 (line 599); psycopg returns `uuid.UUID` for uuid columns, so the
  history group ids compare via `str(...)` at lines 633, 712 and 828. All 9 tests pass.
- **D-3 (minor, coverage tooling — resolved).** Portal line coverage measured at **89.3%**
  overall with every changed source file ≥ 80% (details in Coverage); 290/290 tests; the
  ephemeral provider was fetched into the npm exec cache and no manifest or lockfile was
  touched.

## Defects

D-1 through D-5, F-1 and the merged-tree findings M-1, M-2 and M-3 are **fixed and verified**.
D-6 is a pre-existing, out-of-scope Studio styling defect recorded as advisory minor (open,
owner frontend-developer, board red-flag m-6050). All rows kept for the record:

| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Root-cause hypothesis | Owner | Status |
|---|---|---|---|---|---|---|---|---|---|
| D-1 | blocker | A group assignment moves the project to the group's queue; A project manager claims a project waiting in their group's queue; Group admin assigns a queued project to a member; A group-owned project reports the group's name; A rule targeting a user group assigns the project to the group's queue | `uv run pytest tests/integration/test_assign_through_groups.py -q` | 200 with `ownerGroupId`/`ownerGroupName`/`ownerDisplayName`, the group queue/read and one `CustomerProjectAssignmentChangeEvent`; all legs pass | 5 legs returned `500 InternalServerError` with `TypeError: Object of type UUID is not JSON serializable` | `services/project-management/src/project_management/events.py:242`, `events.py:511`, `domain/assignment.py:505-528`/`:918`, `assignment.py:787` | psycopg returns `uuid.UUID` for uuid columns; the group-owner ids were not coerced to `str` at the resource/event boundaries (the fakedb returns strings, so service unit tests passed). Fixed with `_id_text` at the resource/event boundaries plus UUID unit tests. | backend-developer | fixed & verified (board m-5932 closed; 9/9 integration, 1427 unit) |
| D-2 | major | Matching rule assigns the owner at creation / Rule change takes effect for the next project (delivered integration regression) | `uv run pytest tests/integration/test_pm_assignment_target_coverage.py -q` | 13 passed; rule-mode `actor_user_id == str(rule["id"])` per design | 1 failed (`'r0000000-0000-4000-8000-000000000001' == 'pm-contract-sub'` at line 472) | `tests/integration/test_pm_assignment_target_coverage.py:472` vs intended behaviour `domain/assignment.py:905/918` | The delivered test asserted the old rule-mode actor; row 33 `Writes` now includes the file and line 472 asserts the seeded rule id exactly | delivery-planner (reservation) / test-engineer (assertion) | fixed & verified (board m-5935 closed; 13/13 passed, one-line diff) |
| D-3 | minor | Coverage of changed package `apps/project-portal` (process gap) | `npm --prefix apps/project-portal test -- --coverage` (or the ephemeral run in Suites) | Line coverage ≥ 80% recorded under Coverage | `@vitest/coverage-v8` absent from the lockfile so the in-repo command reports `MISSING DEPENDENCY` | `apps/project-portal/package.json` / `vitest.config.ts` (no coverage provider) | Measured with the ephemeral npm-exec-cache provider and a temp out-of-repo config; 89.3% overall lines, every changed file ≥ 80%; manifests untouched | test-engineer | resolved by measurement |
| D-4 | minor | A group assignment moves the project to the group's queue; A project manager claims a project waiting in their group's queue; Group admin assigns a queued project to a member; A rule targeting a user group assigns the project to the group's queue (test-side assertions) | `uv run pytest tests/integration/test_assign_through_groups.py -q` | 9 passed; outbox count exact and group ids compared correctly | 4 assertion failures after the D-1 fix: outbox count 2 vs 1 (line 599) and `UUID(...)` vs `str` at lines 633, 712, 828 | `tests/integration/test_assign_through_groups.py` | The seeded project is inserted directly (no create outbox event) so count is 1; psycopg returns `uuid.UUID` for uuid columns, so the history group ids are compared through `str(...)`; assertions kept exact | test-engineer | fixed & verified (9/9 passed) |
| D-5 | minor | Real-Cedar router decisions in `tests/security/test_pm_assignment_policy.py` when run in the same pytest session after `tests/security/test_assign_through_groups.py` | `uv run --with cedarpy pytest tests/security/test_assign_through_groups.py tests/security/test_pm_assignment_policy.py -q` | 34 passed | 8 failed with 500 `InternalServerError` caused by `ResourceNotFoundException` on DynamoDB `PutItem` (missing table) | `tests/security/test_assign_through_groups.py` module fixture `_moto_idempotency_tables` | `identity_wsgi` sets `IDEMPOTENCY_TABLE_NAME=galaxy-idempotency-contract` at import; the shared `IdempotencyGateway` caches its persistence layer on first use, so the ATG module bound it to that table while the next module's mock created only the project-management table. Fixed by wrapping the module fixture in `idempotency_table_env()` (already imported) so the shared table is created and used consistently. | test-engineer | fixed & verified (21 + 13 alone, 34 combined) |
| D-6 | minor (advisory, pre-existing) | A redrive command submitted through the Studio address reaches the event hub (Studio dead-letter confirm dialog layout) | `npm --prefix apps/studio run build`; open `/operations/dead-letter` as `eventOperator` and click Redrive: the confirm button's bounding box is y=793 in a 1280x720 viewport (outside the viewport); the hosted-live e2e activates it with focus + Enter | A centred, pointer-usable confirmation dialog | Built Studio CSS lacks ui-kit Tailwind utilities (`left-1/2`, `top-1/2`, `-translate-x/y-1/2`, `z-50`, `p-5`, `inset-0`); the dialog is `position: fixed` at the bottom edge outside the viewport; keyboard focus + Enter works | `apps/studio/vite.config.ts` (Tailwind scan root `apps/studio`) / `packages/ui-kit/src/theme.css` (no `@source` for ui-kit) | Tailwind v4 auto-scans only the Vite root, so `packages/ui-kit` utilities are not generated in the Studio bundle (the Portal has them because its own `TargetOwnerDialog` repeats the same classes). Pre-existing from `5779f54c`; `apps/studio` is out of this change's writes. | frontend-developer (board red-flag m-6050) | open (advisory, pre-existing, out of scope) |
| F-1 | major (verification only) | The user directory provides a display name and group memberships / A user group that owns projects cannot be deleted (security suites run together in one pytest session) | `uv run --with cedarpy pytest tests/security/test_assign_through_groups.py tests/security/test_user_groups.py -q` | 33 passed (13 + 20) in both module orders | 14 failed in `test_user_groups.py` with HTTP 500 `InternalServerError` (missing `galaxy-idempotency-contract` table) | `tests/security/test_assign_through_groups.py` module fixture and deletion-guard test | The ATG module fixture held `IDEMPOTENCY_TABLE_NAME` at the project-management table and the deletion-guard leg drove the identity-access handler under it, so that handler's process-wide `IdempotencyGateway` cached a persistence layer bound to the project-management table; `test_user_groups.py` creates only the identity-access table. Fixed by running the identity-access leg under `_identity_idempotency_env()` (`galaxy-idempotency-contract`), a table this module's fixture also creates. | test-engineer | fixed & verified (board m-6066; both orders 33/33, policy+user_groups 41/41, assign+policy 34/34) |
| M-1 | major (main-merged test stale on merged tree) | The Studio-consumed contracts are byte-identical to the received ones (main-merged `tests/contract/test_studio_shell_and_admin.py`) | `uv run pytest tests/contract/test_studio_shell_and_admin.py::test_studio_contract__contracts__digest_guard_unchanged -q` | Pass on the merged tree: the guard accounts for this branch's additive identity-access 1.4.0 / project-management 1.6.0 contract edits and pins the merged digests | 1 failed, 9 passed: pinned `openapi/identity-access.yaml` digest d7dd017a… != merged d3189f03…; the no-delta assertion against `origin/main` also includes this branch's contract edits | `tests/contract/test_studio_shell_and_admin.py` (`CONTRACT_DIGESTS`, `_branch_base`, line 991) | Main's Studio shell/admin change pinned contract digests on its own pre-merge branch; after merging origin/main into this change the merged contracts legitimately include this change's additive identity-access/project-management edits. Reconciled in this run under the coordinator grant: fixed-range 896ec001..9ee9e47d no-delta proof plus current-tree digest sync. | test-engineer | fixed & verified (reconciled in this run; contract 10/10 / security 15/15; fixed range 896ec001..9ee9e47d + current-tree checks) |
| M-2 | major (main-merged test stale on merged tree) | Studio shell/admin security source assertions (main-merged `tests/security/test_studio_shell_and_admin.py`) | `uv run pytest tests/security/test_studio_shell_and_admin.py::test_studio_security__source__infra_additive_lines_only_and_no_new_csp_origin_iam_secret_or_resource -q` | Pass on the merged tree with the guard's intended invariants (no new CSP origin beyond sign-in/documents/live host, no new IAM/secret/resource, additive modelRegistry/eventHub/portal lines only) | 1 failed, 14 passed: `assert "connect: [signIn, documents]" in hosting` fails; merged `web-hosting-stack.ts` uses `portalConnect` (+ live-channel host) and `runtimeConfig({ ...baseConfig, ...(liveChannelUrl ...) })`, and `_added_lines` only allows modelRegistry lines while `galaxy.ts` also carries eventHub/portal props | `tests/security/test_studio_shell_and_admin.py:1280` and the `_added_lines`/`runtimeConfig(baseConfig)` assertions | The literal source assertions were written for main's pre-merge web-hosting-stack; this change's legitimate live-channel/eventHub hosting edits and galaxy.ts props were merged into it. Reconciled in this run under the coordinator grant: fixed-range Studio-admin proof unchanged; live current-tree connect-src/API-pick/runtime-config/no-key/no-resource checks. | test-engineer | fixed & verified (reconciled in this run; contract 10/10 / security 15/15; fixed range 896ec001..9ee9e47d + current-tree checks) |
| M-3 | minor (main-merged test isolation) | Main-merged agent-runtime + plan-item-sites integration suites run together | `uv run --all-packages pytest tests/integration/test_agent_runtime_and_mcp_gateway.py tests/integration/test_plan_item_sites.py -q` | Both files pass together (agent 39 + 1 skipped, plan 31) | 22 failed, 48 passed, 1 skipped: agent-runtime tests fail with `AuthenticationError: InvalidToken`; each file alone passes (agent 39 + 1 skipped; plan 31) and agent+studio passes (48 + 1 skipped) | `tests/integration/test_plan_item_sites.py:120-129` (module import pops `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY` and imports `orchestration_wsgi.py`, which sets `GALAXY_AUTH_JWKS_URL` at collection) and/or `tests/integration/test_agent_runtime_and_mcp_gateway.py:315-330` (`_environment` auth setup) | Shared-process environment pollution between the two main-merged integration modules: importing plan_item_sites mutates auth/AWS env before agent-runtime tests execute, breaking token verification. Reconciled in this run under the coordinator grant: env snapshot restored after harness setup and a module-scoped env-restoring fixture; agent-runtime file untouched. | test-engineer | fixed & verified (plan 31, agent 39+1 skip, both orders 70+1 skip, all three 79+1 skip; agent file untouched) |

No open defects in this change's own scope. D-6 (advisory minor, board red-flag m-6050, owner
frontend-developer) remains open; M-1, M-2 and M-3 are fixed and verified (see Merged-tree
reconciliation). The delivered 204 delete assertions in
`tests/contract/test_user_groups.py::test_admin_deletes_user_group` and
`tests/security/test_user_groups.py::test_successful_group_changes_write_expected_audit_actions_and_targets`
remain unchanged (their bodies show no diff besides the additive `displayName`/`userGroups`
field allow-list in the search assertion). The delivered integration file was changed only at
line 472 as instructed.

## Threat-model evidence status

- **Cedar statements and counts (task 6.2 / 9.3).** `INFRA::project-management-stack` asserts
  20 policies (15 delivered + 5 new: `ProjectManagementGroupQueueAssign`,
  `ProjectManagementGroupQueueClaim`, `ProjectManagementGroupQueueReadGroup`,
  `ProjectManagementGroupQueueReadCollection`, `ProjectManagementReadAssignmentTarget`), the
  two in-place `has`-guards (`context has targetOwner`, `context has targetUserId`),
  `principal is User` on every new permit, no `GroupTarget` permit text,
  `internalReadOnly` absent from every mutation and `GroupQueue` read permit. The new
  real-Cedar suite re-asserts the same over the deployed text
  (`ATG-SEC::test_cedar_policy_text_matches_the_stacks_and_counts`,
  `test_policy__group_queue_claim_and_assign_matrix`,
  `test_policy__group_queue_read_and_assignment_target_matrix`,
  `test_policy__has_guards_rule_scope_and_deny_by_absence`); the delivered real-Cedar matrix
  (`PM-POLICY`, 21 tests) stays green with the one drift-fragment change.
- **Real-Cedar decisions (router).** ISS-1 / ADV-1 / ADV-7 claim matrix; m-5834 claim/assignment
  separation; group-admin assign allow/deny (member, non-member, outside groups, person-owned,
  ineligible member, removed admin/member); group queue member/admin reads and outsider deny;
  `readAssignmentTarget` allow/deny; `GroupTarget` deny for PGM/group admin; PGM group-target
  rule deny / admin allow; omitted `targetOwner` deny (not an evaluation error); non-owner
  transfer; M2M deny on every new route — `ATG-SEC::test_router__*` (6 tests).
- **Fail-closed paths.** Policy outage 503 `PolicyServiceUnavailable`, directory failure 503
  `ServiceUnavailable`, reserved context keys rejected before any VP call/audit
  (`UG-SEC::test_reserved_context_keys_rejected_before_any_vp_call_or_audit`), force-fail
  toggle (`UG-SEC::test_policy_outage_and_force_fail_are_503_fail_closed_no_change`).
- **Idempotency and no-event refusals.** See Operational evidence; `ATG-SEC` asserts no outbox
  row and no published event on every refusal leg; the single event on success is asserted in
  `ATG-CONTRACT::test_admin_assigns_unassigned_project_to_group_with_event_and_history`,
  `test_assign_between_groups_transfer_to_person_and_closed_project_409`,
  `test_group_admin_assigns_member_and_refusals_name_the_failing_condition`,
  `test_claim_group_owned_project_member_200_non_member_403_without_group_name`.
- **Deletion guard 409/503 and ADV-3.** See Operational evidence; the 409 message is bounded
  (10 listed/120-char/`and N more`), the group/children/audit are untouched, the blocked metric
  fires, malformed SSM values send no request and no token, and the valid value is cached.
- **Display-name precedence and zero extra queries.** `packages/py-common/tests` (directory
  goldens; `policy.py` default context byte-identical with zero extra queries), identity
  `IA-UNIT-U::test_user_directory__*` (recorded name → email → identifier, blank trims, batch
  reads), `PM-READS::test_project_reads_report_owner_display_name_by_email_name_and_identifier`,
  `PM-READS::test_empty_page_and_unowned_page_perform_no_name_queries`,
  `PM-DOMAIN::test_assignment_authorization_non_opt_in_performs_zero_group_queries`.
- **Search escaping / LIKE safety.** Shared `escape_like` goldens in `py-common`; explicit
  literal-search contract/unit cases above; `PM-DOMAIN::test_module_carries_no_flagged_sql_constructions`.
- **Secrets / PII.** `SEC-CONFIG::test_security__runtime_config_and_portal_bundle_carry_no_publishing_key`
  (no `events-api-key`/`apiKey`/`SecretValue` in the hosting stack; publish key secret only in
  the events stack's bridge; no AppSync key literal in the Portal source); infra web-hosting
  tests assert neither runtime config matches `/secret|password|api[_-]?key|token|authorization/`
  or `da2-`; logs carry no token/email/malformed value (`UG-SEC::test_delete_guard_malformed_ssm_value_never_logged_and_sends_no_token`,
  `UG-SEC::test_refusal_and_search_logs_carry_no_search_term_email_or_payload`). The
  `secret_scan_gate.py` live gate could not run here (exit 2, needs an active AWS/Langfuse
  session) and is recorded as SKIP.
- **m-5834 / ADV-7 choice.** Recorded in the security suite: the non-member claim message is
  `Caller is not a member of the user group that owns project '<id>'` (names the condition in
  words, no group name or id), asserted in `ATG-SEC::test_router__claim_group_owned_member_allows_and_non_member_covering_pm_denies`
  and `ATG-CONTRACT::test_claim_group_owned_project_member_200_non_member_403_without_group_name`.

- **Hosted live channel and Studio forwarding (task 11.1).** `tests/e2e/hosted-live-updates.spec.ts`
  (12 tests) runs the Portal live-channel scenarios and Studio event-hub forwarding against
  the built previews with mocked PKCE/API/WebSocket and the hosting stack's exact
  response-header CSP injected per document (Portal `connect-src` names the live host only
  when configured; Studio `connect-src` names only its origin and sign-in — a cross-origin
  event-hub fetch is blocked with a `connect-src` securitypolicyviolation). The browser
  requests only the Studio's own origin for `/tmf-api/event/v4/*` with the `Authorization:
  Bearer` token, the unsigned request is refused with the event hub's own 401 TMF `Error`,
  the redrive carries an `Idempotency-Key` with no body and a same-key repeat returns the
  original result. CloudFront behaviors (`/tmf-api/event/*` uncached,
  `ALL_VIEWER_EXCEPT_HOST_HEADER`, HTTPS only; Portal banner/`connect-src` with and without
  the live prop; `galaxy.ts` wiring) stay pinned by `infra/test/web-hosting-stack.test.ts`
  (including the task 10.1 wiring assertion) and run live at deploy stage 13.2; the Portal
  config and loaded-script scan carries no publishing key.

## Pending items

- **Task 10.1 — complete (recorded).** Commit `a18bb009` (merged into `b9517eb2`) adds exactly
  the two additive `WebHostingStack` prop lines in `infra/bin/galaxy.ts`
  (`eventHubApiEndpoint: eventHub.apiEndpoint,` and
  `portalLiveChannelUrl: portalEvents.eventsRealtimeEndpoint,`) and the 15-line wiring test in
  `infra/test/web-hosting-stack.test.ts`; typecheck and synth are clean (cdk-nag, no new
  suppression), the two targeted suites pass (51 tests), full infra Jest passes (849 tests, 36
  suites), and board thread m-6035 is acked and answered.
- **Task 11.1 — local part complete; live hosted leg pending deploy stage 13.2.**
  `tests/e2e/hosted-live-updates.spec.ts` has all 12 named tests (7 Portal live-channel, 5
  Studio event-hub forwarding); 12/12 passed against the built previews and 12/12 skip cleanly
  without the base URLs. The real hosted run against the released dev deployment (real Cognito
  users, real CloudFront forwarding/CSP/AppSync) belongs to deploy stage 13.2, after this
  change's release.
- **Merged-tree findings M-1/M-2/M-3 — fixed and verified under the coordinator grant.**
  `tests/contract/test_studio_shell_and_admin.py` (M-1) and
  `tests/security/test_studio_shell_and_admin.py` (M-2) are reconciled with fixed-range
  `896ec001..9ee9e47d` Studio-admin proofs and live current-tree checks; all assertions that
  moved and why are listed under Merged-tree reconciliation. `tests/integration/test_plan_item_sites.py`
  (M-3) no longer mutates the process env at collection/import (env snapshot restored after
  harness setup; module-scoped env-restoring fixture). Both integration module orders pass
  (70 passed / 1 skipped), each alone passes, and
  `tests/integration/test_agent_runtime_and_mcp_gateway.py` is unchanged. No production
  behaviour changed.
- **Deploy stage 13.1–13.2** — live dev release, real Verified Permissions `.isEmpty()` /
  `containsAny` result, DSQL two-column `CHECK` / `DROP INDEX` outcome, live deletion-guard
  probe, the live hosted-live-updates run and the live smoke legs; none ran in this test stage
  (no live calls).
- **Pre-existing Studio styling defect D-6 (advisory minor, owner frontend-developer, board
  red-flag m-6050)** — the built Studio CSS omits ui-kit Tailwind utilities (`left-1/2`,
  `top-1/2`, `-translate-x/y-1/2`, `z-50`, `p-5`, `inset-0`), so the ui-kit `ConfirmAction`
  dialog used by the Studio dead-letter Redrive renders outside the 1280x720 viewport; pointer
  clicks fail while keyboard focus + Enter works (the hosted-live e2e activates the confirm
  that way). Pre-existing from `5779f54c`; `apps/studio` is out of this change's writes.
  Recommended fix: a Tailwind `@source` for `packages/ui-kit/src` in the Studio app CSS.
- **Coverage provider tooling (residual note, not a blocker)** — `@vitest/coverage-v8` is
  still absent from the repo lockfile; D-3 was measured with the ephemeral npm-exec-cache
  provider and a temp out-of-repo config. A follow-up tooling task should add the provider to
  the workspace dev dependencies so the in-repo command works; manifests were intentionally
  left unchanged in this run.

## Agent evals

No agent, MCP tool, eval set, model profile or simulator changed in this change; none run.
