# Test report: add-notification-service

Verdict: **PASS**
Validation receipt: `df4b8f11-0fbb-4ef1-a570-474606b227ff:1`
Implementation digest: `68ec3f9d44b7d89eee68971268f27ad7457fc81b0902199fa56e814e2dd35e62`
Run: **2026-12-25 20:54 UTC** · git `622d29e7` (worktree `change/add-notification-service`;
the RC-1 fix, test-stage edits and the m-2778 / m-2779 fixes are uncommitted in
the worktree — factory commits)

Status: **re-test after RC-1** (code review, major — contract-only fix:
`contracts/asyncapi/notifications.yaml` operations now reference the
channel-scoped messages; `technical-designer`, two ref lines, no runtime or
code change). Code review verdict is `CHANGES_REQUESTED` on the prior digest
`102cc749…`; this attempt verifies RC-1 and refreshes the receipt/report on the
new digest.

Change under test: the shared notification service — `services/notifications`
(rules-as-data TMF630 API, hub-event consumer with the TM-2 post-commit dedup
ordering, checkpointed deadline sweep + retention, SES/capture email transport
with bounded retries + audited resend, owner-scoped in-app delivery + hub
announcements, scoped MCP-tool mapping, seed + listener-registration CRs) and
`simulators/email-capture` — aligned to the human decisions of 2026-12-25
(m-2727): recipient role `orderOperations` (exact delivered TMF role name),
all six seed rules enabled including `at-risk-placeholder` on
`PlanItemAtRiskRaisedEvent`.

This attempt re-ran the notifications test stage after the **RC-1** fix
(contract-only: `contracts/asyncapi/notifications.yaml:119` and `:135` now use
the channel-scoped refs `#/channels/notificationCreate/messages/NotificationCreateEvent`
and `#/channels/notificationStateChange/messages/NotificationStateChangeEvent`,
matching `project-management.yaml` / `product-ordering.yaml`; **two lines, no
runtime or code change**). The fix is **verified**: `npx --yes @asyncapi/cli
validate contracts/asyncapi/notifications.yaml` exits **0** (0 errors, 0
warnings, 1 info — `asyncapi-latest-version`), `npx openspec validate
add-notification-service --strict` is **valid** (exit 0), and Redocly lint of
both notifications OpenAPI contracts is **valid** (exit 0). All local suites
re-ran green at the new digest: notifications unit **255** (88% lines),
email-capture **22** (94%), contract **57** (37 + 20), security **19**,
project-management unit **787** + contract **193**, infra jest **19**.
The **full real-AWS suite was not re-run** for this contract-only change (per
the assignment; the prior attempt's real-AWS legs remain valid on the same
runtime code): prior full-suite result **12 passed / 1 failed / 0 skipped**
(245.56 s), the single failure being the known **m-2712** email-capture
simulator container race whose single-leg retry **PASSED in 6.67 s** — all
**13 of 13 dev legs** have a passing run; m-2778 / m-2779 were verified live
in the prior attempt. Verdict **PASS**; RC-2…RC-8 and m-2712 remain advisory /
residual follow-ups (see § Review findings).

---

## What changed in this run (test stage)

- **`openspec/changes/add-notification-service/factory/test-report.md`**:
  refreshed header (new digest, timestamp, RC-1 status), recorded the RC-1
  validation evidence and the re-run suites at the new digest, recorded test
  warnings (RC-8) and the RC-2…RC-8 advisory follow-ups, corrected the
  dev-confirmation wording (RC-4: the ten rows without a dev leg rely on
  unit/contract/security tests), and answered m-2814 (RC-4) and m-2816
  (RC-8).
- **No test code changed this attempt.** The test-stage test files below carry
  the edits from prior attempts in this worktree and were re-run as-is:
  `tests/integration/test_notifications_dev.py` (ownerless `t-1` fixture with
  the 201 / `owner: null` assertion, sweep `taskOwner` unresolved record and
  three sweep triggers, reject-all 3-round retry, 120 s capture poll);
  `tests/contract/notifications_wsgi.py` (m-2674
  `deps.set_directory_provider(FakeDSQLProvider(FakeDSQL()))` seam).
- Board: replied to **m-2814** (RC-4 advisory — report sentence corrected;
  hub-listener dev event leg recorded as deferred advisory follow-up; reply
  m-2823) and **m-2816** (RC-8 advisory — warning counts now recorded, harness
  stub-context fix deferred; reply m-2825); RC-1 thread **m-2810** is `fixed`
  and awaits the raiser (`code-reviewer`) to verify/close; RC-3 design decision
  **m-2820** in **m-2809** recorded; advisories m-2811…m-2815 remain open for
  their owners; test-stage review-request posted to `code-reviewer` (m-2824).

No production code was edited by the test engineer.

---

## Traceability

Every `#### Scenario:` in `specs/notifications/spec.md` (9 requirements,
**30 scenarios**) maps to at least one passing automated test. "dev" =
`tests/integration/test_notifications_dev.py` (cloud-marked; runs only with
`GALAXY_RUN_CLOUD_TESTS=1` against the deployed dev stacks). Unit tests are
`services/notifications/tests/` + `simulators/email-capture/tests/`; contract
= `tests/contract/`; security = `tests/security/`.

Real-AWS dev suite (prior attempt, same runtime code; **not re-run** for the
RC-1 contract-only fix — no runtime or code change): **12 passed / 1 failed /
0 skipped** (245.56 s). The single failure was retried once as instructed:
jeopardy email leg **PASS** (6.67 s, m-2712 capture-simulator container race;
in-app had passed in the full run); the **sweep leg PASSED in the full run**
(m-2778 + m-2779 live-verified). All **13 dev legs** have a passing real-AWS
run (rows 1, 2, 4, 7, 9, 10, 12, 13, 14, 16–26; rows 16–19 share the sweep leg
and rows 20–22 share the mark-read leg). Rows **3, 5, 6, 8, 11, 15, 27, 28,
29, 30 have no dev leg**; they are confirmed by their passing unit, contract
and security tests, which are the authoritative oracle for those scenarios
(RC-4 advisory — report wording corrected this attempt).

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 1 | R1 consume hub events, notify within bound | Jeopardy event produces a notification within the propagation bound | unit `test_consumer.py::test_jeopardy_event_produces_a_notification` · dev `test_notifications_dev.py::test_jeopardy_notifies_assigned_pm_with_email` | **PASS** (dev: in-app within bound in the full run; captured email passed on single-leg retry after the m-2712 miss) |
| 2 | R1 | Redelivered event produces no duplicate notification | unit `test_consumer.py::test_redelivered_event_produces_no_duplicate_notification_marker_present`, `::test_crash_before_commit_redelivery_reprocesses_and_unique_key_dedups` · security `test_notifications_security.py::test_tm2_pre_commit_crash_marker_absent_redelivery_reprocesses`, `::test_tm2_marker_write_failure_never_fails_the_message` · dev `::test_redelivery_produces_no_duplicate` | **PASS** (dev PASS) |
| 3 | R1 | Event with no matching rule is ignored | unit `test_consumer.py::test_event_with_no_matching_rule_is_ignored`, `test_matcher.py::test_unlisted_event_type_does_not_match` | **PASS** |
| 4 | R1 | Correlation id is carried into the notification | unit `test_events.py::test_correlation_id_carried_end_to_end`, `test_resolution.py::test_correlation_and_traceparent_propagation` · dev `::test_correlation_propagation` | **PASS** (dev PASS) |
| 5 | R2 rules are managed configuration | Rule creation is idempotent under Idempotency-Key | unit `test_rules.py::test_rule_creation_is_idempotent_under_idempotency_key` · contract `test_notifications_contract.py::test_rule_creation_is_idempotent_under_idempotency_key` | **PASS** |
| 6 | R2 | Invalid rule is rejected with a TMF error | unit `test_rules.py::test_invalid_rule_is_rejected_with_a_tmf_error` · contract `::test_invalid_rule_is_rejected_with_a_tmf_error` | **PASS** |
| 7 | R2 | Rule update takes effect without a deploy | unit `test_rules.py::test_patch_adds_the_email_channel_no_deploy` · contract `::test_patch_uses_merge_patch_content_type` · dev `::test_rule_patch_takes_effect_without_deploy` | **PASS** (dev PASS) |
| 8 | R2 | Unauthorized rule management is forbidden | unit `test_rules.py::test_non_admin_rule_write_is_a_403_with_no_rule_stored`, `test_router.py::test_non_admin_rule_write_is_403_with_no_rule_stored` · contract `::test_unauthorized_rule_management_is_forbidden` · security `::test_cedar_non_admin_rule_write_403_no_data_no_rule_stored` | **PASS** |
| 9 | R3 seed rules cover six categories | Seed rules exist after deployment | unit `test_seed.py::test_seeding_produces_exactly_the_six_rules`, `::test_all_seed_rules_are_enabled`, `::test_at_risk_rule_seeded_enabled`, `::test_po_sent_rule_targets_the_order_operations_role` · dev `::test_seed_rules_exist_after_deployment` | **PASS** (dev PASS — all six enabled, `role:orderOperations`, at-risk on `PlanItemAtRiskRaisedEvent`) |
| 10 | R3 | At-risk event produces a notification | unit `test_seed.py::test_at_risk_rule_seeded_enabled` · dev `::test_at_risk_event_notifies_assigned_pm` | **PASS** (dev PASS) |
| 11 | R3 | Disabled rule produces no notification | unit `test_matcher.py::test_disabled_rule_never_matches` | **PASS** (unit; the revised spec's disabled-rule scenario has no dev leg — the former disabled-at-risk dev leg was replaced by scenario 10) |
| 12 | R3 | PO accepted from CPQ notifies order operations | unit `test_seed.py::test_po_sent_rule_carries_the_acknowledged_filter`, `::test_po_sent_rule_targets_the_order_operations_role`, `test_resolution.py::test_role_chain_keeps_active_holders_with_email` · dev `::test_po_accepted_notifies_order_operations` | **PASS** (dev PASS — `ops-1` and `pm-1` in-app + email) |
| 13 | R4 recipient resolution at event time | Jeopardy notifies the currently assigned PM | unit `test_resolution.py::test_jeopardy_notifies_the_currently_assigned_pm` · dev (jeopardy leg, scenario 1) | **PASS** (dev PASS — `pm-1`, assigned to `customer-b`, received it) |
| 14 | R4 | Unresolved specifier produces no notification and is recorded | unit `test_consumer.py::test_unresolved_specifier_recorded_and_event_continues`, `test_resolution.py::test_task_owner_without_owner_records_unresolved`, `test_sweep.py::test_sweep_with_in_app_only_rules_needs_no_email_transport` · dev `::test_unresolved_specifier_recorded_and_listed` (order-404 path) + sweep leg ownerless-`t-1` `taskOwner` assertion | **PASS** (dev PASS — both order-404 path and the sweep `t-1` `sweep:<t-1>:task-due:…` unresolved record) |
| 15 | R4 | Duplicate resolution yields one notification | unit `test_consumer.py::test_duplicate_resolution_yields_one_notification`, `test_resolution.py::test_union_deduplicates_on_user_id` | **PASS** |
| 16 | R5 deadline sweep once per due date | Task within the window produces one due notification | unit `test_sweep.py::test_task_within_the_window_produces_one_due_notification`, `::test_window_edges`, `::test_sweep_with_in_app_only_rules_needs_no_email_transport`, `test_notify.py::test_send_emails_with_only_in_app_items_never_resolves_transport` · dev `::test_sweep_due_and_overdue_once_per_due_date` | **PASS** (dev PASS — sweep completed, `t-2` notified; m-2778 fix verified live) |
| 17 | R5 | Second sweep does not re-notify the same due date | unit `test_sweep.py::test_second_sweep_does_not_re_notify_the_same_due_date` · dev (same leg, second trigger) | **PASS** (dev PASS — silent) |
| 18 | R5 | Overdue task is notified once | unit `test_sweep.py::test_overdue_task_is_notified_once`, `::test_overdue_by_one_day_notifies` · dev (same leg) | **PASS** (dev PASS — `t-3` overdue once) |
| 19 | R5 | Due-date change re-opens notification | unit `test_sweep.py::test_due_date_change_reopens_notification` · dev (same leg, third trigger) | **PASS** (dev PASS — new due date re-opened) |
| 20 | R6 recipients read only their own | User lists own unread notifications | unit `test_notifications_read.py::test_user_lists_own_unread_notifications` · security `::test_v1_list_ignores_filters_naming_another_user`, `::test_v1_unread_count_is_owner_keyed` · dev `::test_mark_read_unread_count_and_foreign_404` | **PASS** (dev PASS — as `pm-1`) |
| 21 | R6 | Mark-as-read is idempotent | unit `test_notifications_read.py::test_mark_as_read_is_idempotent` · dev (same leg) | **PASS** (dev PASS) |
| 22 | R6 | Reading another user's notification is forbidden | unit `test_notifications_read.py::test_reading_another_users_notification_is_forbidden`, `::test_mark_read_foreign_id_is_a_404_and_marks_nothing` · contract `::test_foreign_notification_id_is_indistinguishable_from_missing` · security `::test_v2_foreign_id_404_carries_no_content`, `::test_v1_mark_read_foreign_id_marks_nothing` · dev (same leg) | **PASS** (dev PASS — `pm-1` got indistinguishable 404 on `ops-1`'s notification) |
| 23 | R7 email bounded retries + ops visibility | Successful email delivery is recorded | unit `test_consumer.py::test_successful_email_delivery_is_recorded` · dev (jeopardy leg, email half) | **PASS** (unit + dev PASS on retry; first full-run attempt missed the capture inbox — m-2712 flake, retried once per instruction) |
| 24 | R7 | Failing transport exhausts bounded retries | unit `test_consumer.py::test_failing_transport_exhausts_bounded_retries` · dev `::test_reject_all_exhausts_then_ops_resend_sends` (exhaustion half) | **PASS** (unit + dev PASS — reject-all observed 3 auto attempts → `state=failed` with `lastError`) |
| 25 | R7 | Operations resends a failed delivery | unit `test_ops.py::test_operations_resends_a_failed_delivery` · contract `::test_resend_succeeds_with_audited_attempt`, `::test_resend_state_guards_are_409` · dev `::test_reject_all_exhausts_then_ops_resend_sends` | **PASS** (dev PASS — m-2757 fixed and verified live; resend 200, `state=sent`, audited resend attempt with `operatorUserId`) |
| 26 | R7 | Recipient without an email address gets in-app only | unit `test_consumer.py::test_recipient_without_email_gets_in_app_only` · dev `::test_pm_noemail_gets_in_app_only` | **PASS** (dev PASS) |
| 27 | R8 announced for live UI updates | Created notification is announced | unit `test_events.py::test_create_event_envelope_shape`, `::test_outbox_row_written_in_the_same_transaction` · security `::test_v3_announced_payloads_carry_no_email_field` — the connected-view half is the owning UI change (normative interface carried forward) | **PASS** |
| 28 | R8 | Read state change is announced | unit `test_notifications_read.py::test_read_state_change_is_announced`, `test_events.py::test_state_change_envelope_changed_fields_only` | **PASS** |
| 29 | R9 scoped read-only agent tool | Agent lists the calling user's notifications | unit `test_notifications_read.py::test_list_has_no_recipient_parameter` · security `::test_r9_tool_mapping_returns_only_caller_rows_no_state_change`, `::test_cedar_user_endpoints_carry_no_policy_call` — gateway target registration carried to roadmap #8/#13 | **PASS** |
| 30 | R9 | Tool cannot reach another user's data | security `::test_r9_tool_mapping_returns_only_caller_rows_no_state_change`, `::test_v1_list_ignores_filters_naming_another_user` | **PASS** |

**30/30 scenarios mapped**, every scenario has at least one passing automated
test. **20 rows** (1, 2, 4, 7, 9, 10, 12, 13, 14, 16–26) also have a passing
real-AWS dev confirmation: **13 of 13 dev legs** have a passing run — 12 in the
prior attempt's full suite plus the jeopardy/email leg on its single retry
(m-2712, known minor simulator container race). Rows **3, 5, 6, 8, 11, 15, 27,
28, 29, 30** have no dev leg and rely on their passing unit, contract and
security tests (RC-4 advisory — wording corrected this attempt).

### Review focus (tasks.md)

| Review focus item | Test(s) | Result |
|---|---|---|
| Event-derived content with embedded line breaks (`\r`/`\n`): plain-text email, CR/LF stripped from rendered subject and addresses | unit `test_transport.py::test_strip_crlf`, `::test_capture_strips_crlf_from_subject_and_addresses`, `::test_ses_plain_text_content_and_crlf_strip`; `test_templates.py::test_no_execution_engine_in_the_module`, `::test_render_is_pure_no_side_effects`; `test_consumer.py::test_successful_email_delivery_is_recorded` (stored rendered content) | **PASS** |
| A resolved recipient with no email address on file (`pm-noemail`, role holders without one): in-app only, no send, no delivery record, not a failure | unit `test_consumer.py::test_recipient_without_email_gets_in_app_only`, `test_resolution.py::test_user_specifier_resolves_with_email_optional` · dev `::test_pm_noemail_gets_in_app_only` | **PASS** (dev PASS) |
| A redelivered event after a crash before commit or a failed marker write: exactly one notification | unit `test_consumer.py::test_crash_before_commit_redelivery_reprocesses_and_unique_key_dedups`, `::test_marker_write_failure_never_fails_the_message` · security `::test_tm2_pre_commit_crash_marker_absent_redelivery_reprocesses`, `::test_tm2_marker_write_failure_never_fails_the_message` · dev `::test_redelivery_produces_no_duplicate` | **PASS** (dev PASS) |
| A caller reading or marking read another user's notification id: indistinguishable 404 TMF Error, no content, no state change | unit `test_notifications_read.py::test_reading_another_users_notification_is_forbidden`, `::test_mark_read_foreign_id_is_a_404_and_marks_nothing` · contract `::test_foreign_notification_id_is_indistinguishable_from_missing` · security `::test_v2_foreign_id_404_carries_no_content`, `::test_v1_mark_read_foreign_id_marks_nothing` · dev mark-read leg | **PASS** (dev PASS) |
| A task due date on a window edge or changed after notification: one notification per category per due date; only a new due date re-opens | unit `test_sweep.py::test_window_edges`, `::test_due_date_change_reopens_notification`, `::test_overdue_by_one_day_notifies`, `::test_sweep_with_in_app_only_rules_needs_no_email_transport` · dev `::test_sweep_due_and_overdue_once_per_due_date` | **PASS** (dev PASS — sweep leg green after m-2778 / m-2779 fixes) |

---

## Suites

All suites below were run in this working tree at the implementation digest
above (separate pytest processes — the delivered convention: combining the
security harness with the unit suites in one process collides on the
process-wide `authenticate` injection, m-0200). This attempt re-ran every
local suite plus the validators after the RC-1 contract-only fix; the
real-AWS dev suite rows are the **prior attempt's** results (same runtime
code — RC-1 changed no runtime file — and not re-run per the assignment).

| Suite | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|
| `services/notifications/tests` (`uv run pytest -q --cov=notifications`) | **255** | 0 | 0 | 3.57 s |
| `simulators/email-capture/tests` (`uv run pytest -q --cov=email_capture_simulator`) | **22** | 0 | 0 | 0.39 s |
| `tests/contract/test_notifications_contract.py` + `test_notifications_email_capture_contract.py` (`uv run --with schemathesis pytest -q`) | **57** (37 + 20) | 0 | 0 | 12.74 s |
| `tests/security/test_notifications_security.py` (`uv run pytest -q`) | **19** | 0 | 0 | 3.82 s |
| `services/project-management/tests` (`uv run pytest -q`) — regression re-run | **787** | 0 | 0 | 63.62 s |
| `tests/contract/test_project_management_contract.py` (`uv run --with schemathesis pytest -q`) — regression re-run | **193** (9 xfailed, 3 xpassed) | 0 | 0 | 112.81 s |
| `infra` jest `test/notifications-stack.test.ts` — regression re-run | **19** | 0 | 0 | 6.05 s |
| `tests/integration/test_notifications_dev.py` **real AWS, full suite** — prior attempt, not re-run (`GALAXY_RUN_CLOUD_TESTS=1 AWS_PROFILE=aws-toolkit uv run pytest -q -rs`) | **12** | **1** | 0 | 245.56 s |
| ↳ retry `::test_jeopardy_notifies_assigned_pm_with_email` (m-2712) | **1** | 0 | 0 | 6.67 s |

Warnings (RC-8, now recorded): notifications unit **38**, email-capture **1**,
notifications contract **218**, security **3**, project-management unit
**159**, project-management contract **1,605**, infra jest **0**. Dominant
warning is Powertools
`UserWarning: Couldn't determine the remaining time left. Did you call register_lambda_context on IdempotencyConfig?`
(the test harnesses pass `None` as the Lambda context; production
`tmf_handler` registers the invocation context — harness-only, not a
production defect); project-management tests also emit Metrics
`Dimension 'entry' has already been added`. The harness stub-context fix is
an accepted advisory follow-up (RC-8); the warnings are reported here rather
than omitted.

Full-suite failure and retry (prior attempt, same runtime code):
- `test_jeopardy_notifies_assigned_pm_with_email` at the captured-email
  assertion (`the jeopardy email was not captured`) after the in-app
  notification passed — **m-2712** known email-capture simulator container
  race (in-memory per-container store); the single-leg retry **PASSES in
  6.67 s** (in-app notification + captured email both arrived). The 120 s
  polling budget is already in place; no test change was made.
- All other 12 legs passed in the full run, including
  **`test_sweep_due_and_overdue_once_per_due_date`** (first sweep notifies
  `t-2`, ownerless `t-1` records a `taskOwner` unresolved resolution, second
  sweep silent, due-date change re-opens) and the resend leg.

Other gates (all re-run this attempt):
- Validation receipt:
  `node .factory/node_modules/software-factory/bin/software-factory.mjs validation check add-notification-service`
  returned `df4b8f11-0fbb-4ef1-a570-474606b227ff:1` before preparing tests and
  again after the suites — matches the assignment (not stale/replaced).
- `npx --yes @asyncapi/cli validate contracts/asyncapi/notifications.yaml`:
  **exit 0** — 0 errors, 0 warnings, 1 info (`asyncapi-latest-version` note
  only). **RC-1 is fixed** (channel-scoped operation message refs at :119 and
  :135; same form as `project-management.yaml:346-347` and
  `product-ordering.yaml:125`).
- `npx openspec validate add-notification-service --strict`: **valid**
  (exit 0; 9 requirements, 30 scenarios).
- `npx --yes @redocly/cli lint contracts/openapi/notifications.yaml
  contracts/openapi/simulators/email-capture.yaml`: **valid** (exit 0).
- `uv run ruff check` on the test-stage files
  (`tests/integration/test_notifications_dev.py`,
  `tests/integration/conftest.py`, `tests/contract/notifications_wsgi.py`,
  `tests/contract/email_capture_wsgi.py`,
  `tests/contract/test_notifications_contract.py`,
  `tests/contract/test_notifications_email_capture_contract.py`,
  `tests/security/test_notifications_security.py`,
  `tests/security/secret_scan_gate.py`): **clean** (exit 0). The pre-existing
  `ruff format` diff in `tests/contract/notifications_wsgi.py` at HEAD remains
  (delivered gate is `ruff check`); no test file changed this attempt.
- Implementation digest:
  `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-notification-service`
  returned `68ec3f9d44b7d89eee68971268f27ad7457fc81b0902199fa56e814e2dd35e62`
  both immediately **before** and immediately **after** the re-run local
  suites — the implementation did not change during verification. The prior
  attempt's real-AWS suite ran at `102cc749…`; the only implementation-side
  diff since is the two-line AsyncAPI ref change (RC-1, no runtime effect).

---

## Coverage

| Package | Lines % | Threshold | Notes |
|---|---|---|---|
| `notifications` | **88%** (2429 stmts, 287 miss) | 80% ✓ | +3 m-2778 unit pins (`test_notify.py` x2, `test_sweep.py` x1); residual: lazy M2M/registration/AppSync client paths exercised only against real AWS |
| `email_capture_simulator` | **94%** (253 stmts, 16 miss) | 80% ✓ | residual: lazy secrets client + `slow`-scenario latency branch |

Both changed packages meet the ≥ 80% line-coverage threshold.

---

## Operational evidence

- **RC-1 (verified fixed this attempt — contract-only):**
  `contracts/asyncapi/notifications.yaml:119` and `:135` now reference the
  channel-scoped messages
  `#/channels/notificationCreate/messages/NotificationCreateEvent` and
  `#/channels/notificationStateChange/messages/NotificationStateChangeEvent`.
  `npx --yes @asyncapi/cli validate contracts/asyncapi/notifications.yaml`
  exits **0** (0 errors, 0 warnings, 1 info version note);
  `npx openspec validate add-notification-service --strict` is **valid** (exit
  0); Redocly lint of `contracts/openapi/notifications.yaml` and
  `contracts/openapi/simulators/email-capture.yaml` is **valid** (exit 0).
  The diff is exactly the two ref lines; no contract semantics or runtime
  change. Board thread m-2810 is `fixed` — the raiser (`code-reviewer`)
  verifies/closes.
- **m-2778 (verified live in the prior attempt, fixed):** `notify.send_emails` now resolves
  `deps.get_transport()` lazily inside the item loop after the
  `item.email_row_id is None` skip
  (`services/notifications/src/notifications/notify.py`); the preserved
  fail-fast path for email rows is pinned by
  `test_notify.py::test_send_emails_with_email_item_still_requires_a_configured_transport`,
  and the in-app-only path by
  `test_notify.py::test_send_emails_with_only_in_app_items_never_resolves_transport`
  + `test_sweep.py::test_sweep_with_in_app_only_rules_needs_no_email_transport`.
  **Live:** the real-AWS sweep leg
  (`tests/integration/test_notifications_dev.py::test_sweep_due_and_overdue_once_per_due_date`)
  **PASSED in the full run** — the three sweep triggers completed (first
  sweep notified `t-2`, recorded the `taskOwner` unresolved gap for ownerless
  `t-1`, committed checkpoints; second sweep silent; due-date change re-opened
  one further notification). The former `RuntimeError: GALAXY_EMAIL_TRANSPORT
  must be 'ses' or 'capture'` no longer occurs. Verified + closed as raiser.
- **m-2779 (verified live in the prior attempt, fixed — director decision option (a)):**
  `Galaxy-dev-Notifications` stack `UPDATE_COMPLETE` at 2026-12-25
  20:20:41 UTC. `GetFunctionConfiguration` on
  `Galaxy-dev-Notifications-NotificationsSweepFunctio-fJpvJW7MDepp`
  (LastModified 2026-12-25 20:21:11 UTC) shows all four email vars:
  `GALAXY_EMAIL_TRANSPORT=capture`,
  `GALAXY_EMAIL_CAPTURE_URL=https://bzcoscmnsa.execute-api.us-east-2.amazonaws.com`,
  `GALAXY_EMAIL_CAPTURE_API_KEY_SECRET=galaxy/dev/email-capture-simulator/api-key`,
  `GALAXY_EMAIL_FROM_ADDRESS=notifications@galaxy-dev.example`. The sweep role
  `Galaxy-dev-Notifications-NotificationsSweepFunction-Kbtt4QVS9DdD` inline
  policy grants `secretsmanager:GetSecretValue` on the M2M secret and the
  capture API-key secret ARN (no SES grant — transport=capture, mirrors
  api/consumer); design.md Configuration/IAM + prose were reconciled by
  `technical-designer` (reply m-2789); infra jest re-run **19/19** (sweep env
  pins + capture-grant test). Verified + closed as raiser.
- **m-2712 (known email-capture simulator container race, observed once in the prior attempt):**
  in the full suite the jeopardy leg's captured-email assertion missed within
  the 120 s polling budget even though the in-app notification was created and
  the delivery was sent; the single-leg retry **PASSED in 6.67 s**. Test-side
  mitigation remaining in place (120 s poll, reject-all 3-round retry); the
  durable simulator persistence fix stays with `backend-developer`. Reported
  honestly; board thread m-2712 status `fixed`, awaits the raiser
  (`devops-engineer`) to verify/close.
- **m-2757 / m-2758 (verified live in the prior attempt, still green this
  attempt):** api email env + capture grant (resend leg **passed**: 200,
  `state=sent`, audited `operatorUserId`); `POST /projectTask` ownerless
  returns 201 with `owner: null` (fixture `t-1` assertion passed); local
  regression re-runs this attempt: project-management unit **787**, contract
  **193** (9 xfailed, 3 xpassed).
- **Other real-AWS legs passing in the prior attempt's full run (12):** seed rules (six
  enabled, `role:orderOperations`, at-risk on `PlanItemAtRiskRaisedEvent`),
  at-risk event → assigned PM, redelivery dedup (one notification), PO-sent
  → both `orderOperations` holders in-app + captured email, pm-noemail →
  in-app only (no delivery record), rule PATCH without deploy, mark-read +
  unread count + foreign 404, reject-all exhaustion + audited resend,
  unresolved specifier recorded (order-404 path), correlation propagation
  (event → row → captured email → correlationId), AppSync-absent no-op, and
  the sweep leg.
- **Invalid and unauthorized requests:** contract 57/57 and security 19/19
  re-ran green this attempt and pin 401/403/404/400/409/429/503 TMF shapes and
  Cedar fail-closed; the earlier operator smoke (per deploy report) was green
  after the redeploy.
- **Timeouts, bounded retries, duplicate delivery, recovery:** re-confirmed by
  the passing legs (reject-all 3 attempts → failed → resend sent; redelivery
  one row; pm-noemail no send/record; unresolved order path recorded; sweep
  three triggers with checkpoints). `_recover_task_sends` best-effort
  containment unchanged.
- **Exclusions / not run:** Playwright e2e (no UI screens in this change —
  the bell/notification-list surfaces and AppSync subscription auth belong
  to the owning Studio/Portal changes, m-1628/m-1630); ADK evals (no
  agents/gateway in this change — roadmap #8/#13); durable-workflow local
  runner (no durable executions in this component); the full real-AWS dev
  suite was not re-run this attempt (contract-only RC-1 change; prior
  attempt's 13/13 legs remain valid); the task-9.3 hub-listener dev event leg
  is not in the delivered suite (RC-4 advisory — deferred; see Review
  findings). No live load test is applicable (per-event / scheduled
  scale-to-zero Lambdas).

---

## Review findings (code review `factory/review-code.md`, prior digest `102cc749…`; re-tested on `68ec3f9d…`)

| Id | Severity | Owner | Finding | Disposition this attempt |
|---|---|---|---|---|
| **RC-1** | major | technical-designer | AsyncAPI operation message refs not channel-scoped; `@asyncapi/cli validate` exit 11 | **FIXED & verified** — refs channel-scoped at `contracts/asyncapi/notifications.yaml:119,:135`; asyncapi validate exit 0; openspec strict valid; Redocly clean. Board m-2810 `fixed`; raiser (`code-reviewer`) verifies/closes |
| **RC-2** | minor (advisory) | backend-developer | `traceparent` not propagated despite docstring/design/test claim (`resolution.py`, `test_resolution.py`) | Open advisory (m-2812) — not changed this attempt (contract-only re-test) |
| **RC-3** | minor (advisory) | backend-developer + technical-designer | 401/403 from an upstream swallowed as "no one" | Design decision recorded (m-2820 in m-2809): 401/403 → `ResolutionSourceDownError` (source-down), 404 stays a resolution outcome; `design.md` D4 alignment + `resolution.py` classification + 401/403 unit pins are a follow-up, not landed in the RC-1 fix — open advisory |
| **RC-4** | minor (advisory) | test-engineer | Dev suite omits the task-9.3 hub-listener event leg; test report overstates dev confirmation | **Partially addressed** — report wording corrected (10 rows have no dev leg: 3, 5, 6, 8, 11, 15, 27, 28, 29, 30; they rely on unit/contract/security tests); the hub-listener real-AWS event leg is **deferred** (needs a dev run and a test listener registration on the shared hub; no runtime change this attempt) — accepted advisory, reply m-2814 |
| **RC-5** | nit (advisory) | devops-engineer | stale at-risk comment in `infra/lib/notifications-stack.ts` | Open advisory (m-2811) |
| **RC-6** | nit (advisory) | backend-developer | stale comment in `notify.py`; hyphenated `order-operations` fixtures/comment | Open advisory (m-2813) |
| **RC-7** | nit (advisory) | tech-writer | README unit-test count 252 vs 255 | Open advisory (m-2815) |
| **RC-8** | nit (advisory) | test-engineer | Test output warnings unreported | **Partially addressed** — warning counts now recorded in § Suites; the harness stub-context fix (pass a stub Lambda invocation context) is deferred as advisory (m-2816) |
| **m-2712** | minor (residual) | backend-developer (simulator persistence) | email-capture simulator in-memory store container race | Retry/poll mitigation in place; prior attempt 12/1/0 + single-leg retry passed in 6.67 s; board `fixed`, awaits raiser (`devops-engineer`) to verify/close |

---

## Defects

### Open defects (this run)

None — no open blocker or major defect; no new defects raised this attempt.
RC-2…RC-8 are advisory minors/nits recorded above and do not block the verdict.

### Resolved this attempt

| Id | Severity | Scenario | Repro command | Expected | Observed (pre-fix) | Suspected file | Fix / verification | Owner |
|---|---|---|---|---|---|---|---|---|
| **RC-1** | major | Contract validation gate for R8 announcements — `contracts/asyncapi/notifications.yaml` | `npx --yes @asyncapi/cli validate contracts/asyncapi/notifications.yaml` | exit 0, 0 errors (project-management.yaml validates with only the version-info note) | exit 11, 2 errors `asyncapi3-operation-messages-from-referred-channel` at `operations.publishNotificationCreate.messages[0]` (:119) and `operations.publishNotificationStateChange.messages[0]` (:135) | `contracts/asyncapi/notifications.yaml:118-119,134-135` | Fixed: two refs changed to the channel-scoped form `#/channels/<channel>/messages/<Message>`; validator exits 0 (0 errors, 0 warnings, 1 info); openspec strict valid; Redocly clean; diff is two lines, no semantics/runtime change. Board m-2810 `fixed`; raiser (`code-reviewer`) verifies/closes | `technical-designer` |

### Resolved in the prior attempt (recorded for history)

| Id | Severity | Scenario | Repro command | Expected | Observed (pre-fix) | Suspected file | Fix / verification | Owner |
|---|---|---|---|---|---|---|---|---|
| **m-2778** | major | R5 "Task within the window produces one due notification" (dev leg `test_sweep_due_and_overdue_once_per_due_date`; also R5 17/18/19 and the t-1 part of R4 14) | `GALAXY_RUN_CLOUD_TESTS=1 AWS_PROFILE=aws-toolkit uv run pytest tests/integration/test_notifications_dev.py::test_sweep_due_and_overdue_once_per_due_date -q` | Sweep completes; `t-2` gets one task-due notification; ownerless `t-1` records a `taskOwner` unresolved gap with no notification | Sweep Lambda raised `RuntimeError: GALAXY_EMAIL_TRANSPORT` in `notify.send_emails` (eager transport resolution) → run aborted, no notification/checkpoint | `services/notifications/src/notifications/notify.py::send_emails` | Fixed: lazy `deps.get_transport()` inside the item loop after the `email_row_id is None` skip; email-row error path preserved; 3 unit pins added; **live sweep leg PASSED**; verified + closed as raiser | `backend-developer` |
| **m-2779** | minor | Design/config boundary for R2/R5: `email` channel on a sweep-triggered rule | infra jest `test/notifications-stack.test.ts`; `GetFunctionConfiguration` / IAM policy check on `notifications-sweep` | Sweep carries the email transport + grant (director ruling option (a)); rule validation unchanged | Design config marked sweep `—` for `GALAXY_EMAIL_*`; sweep role held no capture-key grant | `openspec/changes/add-notification-service/design.md`; `infra/lib/notifications-stack.ts` | Fixed: design Configuration/IAM/prose reconciled; sweepFunction env adds the four `GALAXY_EMAIL_*` vars; sweep role adds capture-key `GetSecretValue` (no SES); infra jest 19/19; **live config verified**; verified + closed as raiser | `technical-designer` + `devops-engineer` |

### Known residual (not blocking, tracked)

- **m-2712** (minor, raised by `devops-engineer`, simulator persistence with
  `backend-developer`): observed once in the prior attempt (jeopardy
  captured-email miss in the full suite; **passed on single-leg retry** in
  6.67 s). Test-side retry/polling mitigation in place; the in-memory-store
  persistence fix is a `simulators/**` design change outside this change's
  scope. Board status `fixed`; open for the raiser (`devops-engineer`) to
  verify/close.

### Resolved in earlier rounds (recorded for history)

- **m-2757** (major, `devops-engineer` + `technical-designer`): fixed in
  `infra/lib/notifications-stack.ts` (api email env + capture-key grant) and
  design.md › Configuration/IAM. **Verified live in the prior attempt** — the
  real-AWS resend leg passes (200, `state=sent`, audited `operatorUserId`);
  the infra jest pins re-ran 19/19 this attempt. Reply m-2781; verified +
  closed as raiser.
- **m-2758** (major, `backend-developer`): fixed in
  `services/project-management` (`ProjectTaskCreate.owner` optional/nullable,
  PATCH owner clear). **Verified live** — ownerless `POST /projectTask`
  returns 201 with `owner: null`; project-management unit 787 and contract 193
  re-run green this attempt. Reply m-2780; verified + closed as raiser.
- **m-2771** (review-request to `test-engineer`, `devops-engineer`),
  **m-2775** (review-request to `test-engineer`, `backend-developer`): reviewed
  and verified live in the prior test round (replies m-2782 / m-2783); marked
  fixed for the raisers.
- **TEST-N1** (major, backend-developer) — event rules emitted
  `sweepWindowDays: null` (contract ST301); fixed `5e145c21`.
  **TEST-N2** (technical-designer) — `resetSimulator` missing declared `400`;
  fixed `0e4edb50`. **TEST-N3** (technical-designer) — BadRequest prose vs 404
  posture; fixed `0e4edb50`.
- **RC-N1…RC-N5** (code-review findings, backend-developer) — N+1 sibling
  reads; stranded `pending` email deliveries; seeded task rule email channel;
  N+1 attempt queries; nit bundle. Fixed `bad36c32`, regression-verified.
- **m-2704** (major, backend-developer) — `_UrllibTransport` raised
  `HTTPError` on 4xx so the "no one" branch was dead in production; fixed
  `61f916dd`; verified + closed.
- **m-2705** (major, devops-engineer) — fixture users not seeded into the
  identity-access mirror; seeded; verified + closed.
- **m-2720** (blocker, test-engineer → human) — AWS session expired; renewed;
  fixed/verified/closed.
- **m-2693** (major, raised by devops-engineer) — 9.3 `put_events` top-level
  `EventBusName`; fixed in the suite earlier; status `fixed`, awaiting the
  raiser (`devops-engineer`) to verify/close.
- **m-2734 / m-2744 / m-2750** (review-requests to test-engineer) — backend
  seed alignment, regenerated notifications API client, aligned operator smoke
  script: verified and answered in-thread (replies m-2761 / m-2760 / m-2762),
  marked fixed for their raisers to verify/close.

### Observations (not defects of this change)

- `infra/lib/notifications-stack.ts` seed-function comment still says "The
  at-risk rule ships `enabled: false` until add-four-date-model" — stale
  comment only; cosmetic follow-up for devops-engineer (**RC-5**, m-2811).
- `tests/contract/notifications_wsgi.py` has a pre-existing `ruff format` diff
  at HEAD (delivered gate `ruff check` is clean); unchanged this attempt.
- Test-run warnings are harness-only (Powertools idempotency
  `register_lambda_context` from passing `None` as the Lambda context;
  project-management `Dimension 'entry' has already been added`). Counts are
  now recorded in § Suites (**RC-8**, m-2816); the harness stub-context fix is
  deferred as advisory.

---

## Agent evals

No agent/MCP group in this change. The AgentCore Gateway target registration
for `list_my_notifications` (allowlist = exactly `GET /notification`) and the
five eval cases carry to roadmap #8 `add-agent-runtime-and-mcp-gateway` /
#13 `add-project-status-agent` (V-4; design › MCP and agents). R9 is delivered
at the contract + endpoint level and verified by tasks 4.2 + 9.2 (structural
scoping).

---

## Carry-forwards (unchanged from task 9.4)

1. **V-4 — gateway allowlist**: exactly `GET /notification` — roadmap #8/#13.
2. **Five `list_my_notifications` eval cases** — roadmap #13.
3. **AppSync per-user subscription-auth precondition** (TM-6, m-1628/m-1630):
   publish is fail-open and verified no-op-without-config; subscription-side
   per-user auth lands with the owning Studio/Portal UI change.
4. **Installable `notifications` UI surfaces** (bell/list, generated client
   wiring) — owning Studio/Portal changes; the generated client is aligned to
   the revised contract (m-2744).

---

## Verdict rationale

- **RC-1** (code review major) is **fixed and verified** on the current
  digest: `npx --yes @asyncapi/cli validate contracts/asyncapi/notifications.yaml`
  exits **0** (0 errors, 0 warnings, 1 info version note); `npx openspec
  validate add-notification-service --strict` is valid (exit 0); Redocly lint
  of both notifications OpenAPI contracts is valid (exit 0). The fix is
  contract-only (two channel-scoped ref lines), so the prior attempt's
  real-AWS results remain valid: **12 passed / 1 failed / 0 skipped**
  (245.56 s), the single failure the known **m-2712** simulator container
  race, whose single-leg retry **passed in 6.67 s** — all **13 of 13 dev
  legs** have a passing run.
- All local suites re-ran green at this implementation digest (unchanged
  before and after the runs): notifications unit **255**, simulator **22**,
  contract **57**, security **19**; project-management unit **787** + contract
  **193** (9 xfailed, 3 xpassed); infra jest **19**; coverage **88% / 94%**
  (≥ 80%); `openspec validate --strict` valid; `ruff check` clean on the
  test-stage files. Warning counts are recorded in § Suites (RC-8).
- Traceability is **30/30 scenarios mapped**, each with at least one passing
  automated test; **20 rows** also have a passing real-AWS dev confirmation
  (13 dev legs); the other 10 rows (3, 5, 6, 8, 11, 15, 27, 28, 29, 30) rely
  on their passing unit/contract/security tests. All review-focus items pass.
  No open blocker or major defect; RC-2…RC-8 are advisory minors/nits and
  m-2712 is the tracked simulator residual.
- Per the verdict rules the verdict is **PASS**.
