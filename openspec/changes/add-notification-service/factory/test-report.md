# Test report: add-notification-service

Verdict: **CHANGES_REQUESTED** — task **9.3** (the real-AWS integration suite,
the last open test task) was run against the deployed notification-service
after the **m-2693** test-suite fix and is **NOT green: 1 failed, 4 passed,
8 skipped**. Two defects block it, both owned **outside** the tests-only write
scope (reported, not edited): **m-2704** (major, backend-developer) —
`resolution.py` `_UrllibTransport` raises `HTTPError` on 4xx (urlopen raises on
4xx/5xx), so `get_json`'s 4xx→None "no one" branch is dead code in production
and the unresolved-specifier scenario fails against real AWS; **m-2705** (major,
devops-engineer) — the five fixture users are not seeded into the identity-access
`identity_user` mirror, so the email/in-app legs **skip**. The prior
test-hardening verdict (9.1/9.2/9.4) remains **PASS**; 9.3's exit criteria are
blocked by the two defects above.
Prior verdict (regression re-test after the code-review fixes RC-N1..N5,
2026-12-16): **PASS** — notifications unit (233) + security (19) + contract
(57) + email-capture simulator (22) green at HEAD; both red-line regression
pins pass; coverage ≥ 80% (88% / 94%).
Run: **2026-12-23** (task 9.3 real-AWS; the m-2693 one-line fix applied in the
working tree — factory commits) · prior runs 2026-12-16 21:13 / 20:32 / 08:54
UTC · git `c86c35be` at the prior run (fixes: `bad36c32` RC-N1..N5; `5e145c21`
TEST-N1; `0e4edb50` TEST-N2/N3; build committed on main; this stage wrote /
independently verified **tests only — no production code was modified**)

Change under test: the shared notification service — `services/notifications`
(rules-as-data TMF630 API, hub-event consumer with the TM-2 post-commit dedup
ordering, checkpointed deadline sweep + retention, SES/capture email transport
with bounded retries + audited resend, owner-scoped in-app delivery + hub
announcements, scoped MCP-tool mapping, seed + listener-registration CRs) and
`simulators/email-capture`. Build stage: 244 tests green (factory log §9).

This stage delivered tasks **9.1** (contract tests + WSGI harnesses),
**9.2** (security tests carrying V-1/V-2/V-3/V-7, R9, the Cedar fail-closed
legs, the TM-2 crash-window regression and the TM-7 component-prefix check) and
**9.4** (this traceability matrix + coverage + audits + carry-forwards). Task
**9.3** (the real-AWS integration suite) is implemented and **deploy-gated**
(the notification deploy has not run — group 8 devops infra is held until the
retired-versions deploy completes); its 13 cloud-marked legs skip cleanly and
are marked deploy-gated below, per the delivered
`allow-retired-versions-for-lifecycle-orders` precedent.

**Fix re-test (this run):** the TEST-N1 fix (`5e145c21` —
`rules.rule_to_response` omits `sweepWindowDays` when null) and the TEST-N2/N3
contract fixes (`0e4edb50` — email-capture `resetSimulator` declares
`400 BadRequest`; the notifications BadRequest prose aligned to the 404
posture) landed; per the fix-retest plan this run re-ran the two TEST-N1
contract pins, the full contract + security + unit suites as the regression,
and **lifted the email-capture `status_code_conformance` exclusion** (the
technical-designer's flagged follow-up — the generated suite now validates the
delivered `MissingIdempotencyKey` 400 against the declared `BadRequest`). All
green; verdict PASS. m-1876 (user-provisioning gap for the dev-suite email
legs) is a deploy-stage concern answered by the technical-designer (seed-time
fixture users in the identity stack) — 9.3 stays deploy-gated, no test action.

**Regression re-test after the code-review fixes (this run):** the code review
(`factory/review-code.md`, CHANGES_REQUESTED at `4cb8fc9e` — RC-N1/N2 majors,
RC-N3/N4 minors, RC-N5 nit bundle) was fixed in `bad36c32` (backend-developer;
findings m-1938…m-1942 replied + marked fixed in-thread; review-request
m-1987). This run independently re-ran every suite at HEAD and verified the
fixes did not regress anything:

- **RC-N1 (major — N+1 sibling reads on `GET /notification`):** the fix mirrors
  `delivery_last_error` to the in-app sibling in `update_delivery_outcome` and
  builds `emailDelivery` from the in-app row — the per-row
  `repository.get_email_sibling` transactions are gone. Red-line regression
  pin `test_notifications_read.py::test_list_page_issues_exactly_one_notification_query_plus_count`
  **passes**: a `limit=1000` page issues exactly the COUNT + the page SELECT
  (2 notification queries, no `channel = 'email'` sibling lookup).
- **RC-N2 (major — stranded `pending` email deliveries):** the fix adds the
  bounded recovery sender `notify.recover_pending_sends` (same bounded send
  policy, attempt numbering continues the delivery's history, exhaustion →
  `failed` so the audited ops resend owns recovery; `sent`/`failed` rows are
  never touched) wired on all three stranding paths: the consumer **duplicate
  path** (marker present → ack, `consumer.py:235`), the consumer **reprocess
  path** (marker absent → unique-key skip, `consumer.py:336`, gated on a
  skipped email row) and the **sweep checkpoint-skip leg** (`sweep.py:234`,
  best-effort — the next hourly run retries). Regression pins **all pass**:
  `test_consumer.py::test_crash_between_commit_and_send_redelivery_recovers_pending_email`
  (duplicate path), `::test_dedup_skip_reprocess_recovers_stranded_pending_email`
  (reprocess path), `::test_recovery_never_touches_sent_or_failed_rows`
  (negative pin), `test_sweep.py::test_checkpoint_skip_recovers_stranded_pending_email`
  (sweep leg), plus `test_notify.py::test_recovery_continues_the_attempt_numbering`,
  `::test_recovery_exhaustion_marks_failed_for_the_audited_resend` and
  `test_repository.py::test_list_pending_email_rows_returns_only_stranded_rows`.
- **RC-N3 (minor — seed email channel that can never fire):** the two task
  rules now declare `channels: ["in-app"]` — pinned by
  `test_seed.py::test_task_rules_declare_in_app_only`.
- **RC-N4 (minor — N+1 attempt queries on `GET /notificationDelivery`):** the
  attempt fetch is batched per page (`WHERE delivery_id IN (...)`, grouped in
  Python; fakedb gained IN-clause support) — pinned by
  `test_ops.py::test_delivery_list_batches_the_attempt_fetch` and
  `test_repository.py::test_list_attempts_for_deliveries_batches_the_page`.
- **RC-N5 (nit bundle):** per-attempt `Metrics.add_dimension` misuse removed,
  lazy boto3 clients use `config.aws_region()`, the production `assert` in
  `ops.py` raises a TMF error, and the sweep metric was renamed — no test
  surface changed; the full suites cover the touched modules.

11 new tests landed with the fix (233 unit total, up from 222); the security
(19) and contract (57) suites are **untouched and stay green as-is** (the fix
changed no contract). All suites green independently at HEAD; verdict remains
**PASS**.

---

## Task 9.3 — real-AWS integration suite (run 2026-12-23)

The deploy-gated suite `tests/integration/test_notifications_dev.py` was run
against the deployed `Galaxy-dev-Notifications` + `Galaxy-dev-EmailCaptureSimulator`
stack (`GALAXY_RUN_CLOUD_TESTS=1`) after the **m-2693** fix (the top-level
`EventBusName` at line 591 deleted — it `ParamValidationError`'d against real
AWS; the per-entry `EventBusName` is correct and stays; `ruff check` clean).

**Result: 1 failed, 4 passed, 8 skipped (139 s).** Not green. The failing leg
and the skips trace to two defects, both owned **outside** the tests-only write
scope (raised on the board, not edited here):

| Leg | Result | Why |
|---|---|---|
| `test_seed_rules_exist_after_deployment` | **PASS** | six seed rules, at-risk disabled; the admin Cedar-authorized rule list is 200 — independently re-confirms the m-2674 directory-provider fix live |
| `test_disabled_at_risk_rule_produces_nothing` | **PASS** | the at-risk rule stays disabled; the event is consumed without effect |
| `test_rule_patch_takes_effect_without_deploy` | **PASS** | merge-patch adds the email channel, no deploy |
| `test_appsync_config_absent_publish_is_noop` | **PASS** | D7 fail-open — the read surface stays healthy |
| `test_unresolved_specifier_recorded_and_listed` | **FAIL** | **m-2704** (backend-developer) — the consumer's order read 404s → `_UrllibTransport` raises `HTTPError` → `ResolutionSourceDownError`; the unresolved resolution is never recorded. Reproduced twice (not flaky) |
| `test_jeopardy_notifies_assigned_pm_with_email` | SKIP | **m-2705** — pm-1 not mirrored into identity-access with an email |
| `test_redelivery_produces_no_duplicate` | SKIP | m-2705 — pm-1 not mirrored |
| `test_po_accepted_notifies_order_operations` | SKIP | m-2705 — ops-1 not mirrored |
| `test_pm_noemail_gets_in_app_only` | SKIP | m-2705 — pm-noemail not mirrored |
| `test_mark_read_unread_count_and_foreign_404` | SKIP | downstream of m-2705 — the admin caller has no notifications (the jeopardy leg skipped) |
| `test_sweep_due_and_overdue_once_per_due_date` | SKIP | m-2705 — pm-3 not mirrored |
| `test_reject_all_exhausts_then_ops_resend_sends` | SKIP | m-2705 — ops-1 not mirrored |
| `test_correlation_propagation` | SKIP | m-2705 — pm-1 not mirrored |

**m-2704 (major, backend-developer) — product defect, caught only by real AWS.**
`services/notifications/src/notifications/resolution.py` `_UrllibTransport.get`
calls `urllib.request.urlopen`, which **raises** `urllib.error.HTTPError` on any
4xx/5xx (it does not return the response). The transport does not catch it, so
a 404 propagates as an exception; `UpstreamClient.get_json`'s generic
`except Exception` catches it, retries once, then raises
`ResolutionSourceDownError`. The intended `if 400 <= status < 500: return None`
("no one") branch is **dead code in production** — every 4xx is misclassified as
a transient source-down fault. Proven against the live stack:
`_UrllibTransport().get(.../productOrder/<missing>)` → `HTTPError 404`;
`UpstreamClient(...).get_json(...)` → `ResolutionSourceDownError`. The 2xx path
works (which is why the 11.2 smoke is green). Missed by every unit/contract test
because they inject a **fake** transport returning `(status, body)` tuples. This
breaks spec scenario R4 "Unresolved specifier produces no notification and is
recorded" and any 4xx-dependent resolution. Suspected fix: catch `HTTPError` in
`_UrllibTransport.get` and return `(int(exc.code), body)`; add a regression pin
driving a 4xx through a urlopen-like transport.

**m-2705 (major, devops-engineer) — deploy-stage provisioning gap.** The five
fixture users (`pm-1`/`pm-2`/`pm-3`/`ops-1`/`pm-noemail`) are not in the
identity-access `identity_user` mirror (verified live: `GET /user?limit=100`
returns only the two seeded demo users). identity-access has no user-creation
API and `GET /user/{sub}` reads only the DSQL mirror, so the suite's
Cognito-admin-provisioned users are never resolvable and the email/in-app legs
skip. This is the m-1876/m-1903 gap; the technical-designer's m-1903 disposition
assigned the permanent fix to the **deploy stage** (seed-time fixture users in
the identity stack), which tasks 11.1/11.2 did not land. Once seeded, the suite's
`fixture_users` will be adjusted (tests-only) to resolve the seeded users and
9.3 re-run to green.

**Traceability impact:** the 29-scenario matrix below is unchanged — every
scenario still has a passing **unit/contract/security** test. The 9.3 **dev**
legs are the real-AWS confirmation; as of this run they are 4 pass / 1 fail /
8 skip, so the dev-level confirmation of the jeopardy / at-risk / overdue /
task-due / in-app+email / sweep-checkpoint / correlation / unresolved paths is
**pending** the two fixes above.

---

## Traceability

Every `#### Scenario:` in `specs/notifications/spec.md` (9 requirements,
**29 scenarios**) maps to at least one passing automated test. "dev" =
`tests/integration/test_notifications_dev.py` (cloud-marked, **deploy-gated** —
runs after task 11.1). Unit tests are the developers' `services/notifications/
tests/` + `simulators/email-capture/tests/`; contract tests are this stage's
`tests/contract/`; security tests are this stage's `tests/security/`.

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 1 | R1 consume hub events, notify within bound | Jeopardy event produces a notification within the propagation bound | unit `test_consumer.py::test_jeopardy_event_produces_a_notification` · dev `test_notifications_dev.py::test_jeopardy_notifies_assigned_pm_with_email` | PASS (dev deploy-gated) |
| 2 | R1 | Redelivered event produces no duplicate notification | unit `test_consumer.py::test_redelivered_event_produces_no_duplicate_notification_marker_present`, `::test_crash_before_commit_redelivery_reprocesses_and_unique_key_dedups` · security `test_notifications_security.py::test_tm2_pre_commit_crash_marker_absent_redelivery_reprocesses`, `::test_tm2_marker_write_failure_never_fails_the_message` · dev `::test_redelivery_produces_no_duplicate` | PASS (dev deploy-gated) |
| 3 | R1 | Event with no matching rule is ignored | unit `test_consumer.py::test_event_with_no_matching_rule_is_ignored`, `test_matcher.py::test_unlisted_event_type_does_not_match` | PASS |
| 4 | R1 | Correlation id is carried into the notification | unit `test_events.py::test_correlation_id_carried_end_to_end`, `test_resolution.py::test_correlation_and_traceparent_propagation` · dev `::test_correlation_propagation` | PASS (dev deploy-gated) |
| 5 | R2 rules are managed configuration | Rule creation is idempotent under Idempotency-Key | unit `test_rules.py::test_rule_creation_is_idempotent_under_idempotency_key` · contract `test_notifications_contract.py::test_rule_creation_is_idempotent_under_idempotency_key` | PASS |
| 6 | R2 | Invalid rule is rejected with a TMF error | unit `test_rules.py::test_invalid_rule_is_rejected_with_a_tmf_error` · contract `::test_invalid_rule_is_rejected_with_a_tmf_error` | PASS |
| 7 | R2 | Rule update takes effect without a deploy | unit `test_rules.py::test_patch_adds_the_email_channel_no_deploy` · contract `::test_patch_uses_merge_patch_content_type` · dev `::test_rule_patch_takes_effect_without_deploy` | PASS (dev deploy-gated) |
| 8 | R2 | Unauthorized rule management is forbidden | unit `test_rules.py::test_non_admin_rule_write_is_a_403_with_no_rule_stored`, `test_router.py::test_non_admin_rule_write_is_403_with_no_rule_stored` · contract `::test_unauthorized_rule_management_is_forbidden` · security `::test_cedar_non_admin_rule_write_403_no_data_no_rule_stored` | PASS |
| 9 | R3 seed rules cover six categories | Seed rules exist after deployment | unit `test_seed.py::test_seeding_produces_exactly_the_six_rules` · dev `::test_seed_rules_exist_after_deployment` | PASS (dev deploy-gated) |
| 10 | R3 | Disabled at-risk rule produces nothing | unit `test_seed.py::test_at_risk_rule_seeded_disabled`, `test_matcher.py::test_disabled_rule_never_matches` · dev `::test_disabled_at_risk_rule_produces_nothing` | PASS (dev deploy-gated) |
| 11 | R3 | PO accepted from CPQ notifies order operations | unit `test_seed.py::test_po_sent_rule_carries_the_acknowledged_filter`, `test_resolution.py::test_role_chain_keeps_active_holders_with_email` · dev `::test_po_accepted_notifies_order_operations` | PASS (dev deploy-gated) |
| 12 | R4 recipient resolution at event time | Jeopardy notifies the currently assigned PM | unit `test_resolution.py::test_jeopardy_notifies_the_currently_assigned_pm` · dev (jeopardy leg, scenario 1) | PASS (dev deploy-gated) |
| 13 | R4 | Unresolved specifier produces no notification and is recorded | unit `test_consumer.py::test_unresolved_specifier_recorded_and_event_continues`, `test_resolution.py::test_task_owner_without_owner_records_unresolved` · dev `::test_unresolved_specifier_recorded_and_listed` | PASS (dev deploy-gated) |
| 14 | R4 | Duplicate resolution yields one notification | unit `test_consumer.py::test_duplicate_resolution_yields_one_notification`, `test_resolution.py::test_union_deduplicates_on_user_id` | PASS |
| 15 | R5 deadline sweep once per due date | Task within the window produces one due notification | unit `test_sweep.py::test_task_within_the_window_produces_one_due_notification`, `::test_window_edges` · dev `::test_sweep_due_and_overdue_once_per_due_date` | PASS (dev deploy-gated) |
| 16 | R5 | Second sweep does not re-notify the same due date | unit `test_sweep.py::test_second_sweep_does_not_re_notify_the_same_due_date` · dev (same leg) | PASS (dev deploy-gated) |
| 17 | R5 | Overdue task is notified once | unit `test_sweep.py::test_overdue_task_is_notified_once`, `::test_overdue_by_one_day_notifies` · dev (same leg) | PASS (dev deploy-gated) |
| 18 | R5 | Due-date change re-opens notification | unit `test_sweep.py::test_due_date_change_reopens_notification` · dev (same leg, re-open half) | PASS (dev deploy-gated) |
| 19 | R6 recipients read only their own | User lists own unread notifications | unit `test_notifications_read.py::test_user_lists_own_unread_notifications` · security `::test_v1_list_ignores_filters_naming_another_user`, `::test_v1_unread_count_is_owner_keyed` · dev `::test_mark_read_unread_count_and_foreign_404` | PASS (dev deploy-gated) |
| 20 | R6 | Mark-as-read is idempotent | unit `test_notifications_read.py::test_mark_as_read_is_idempotent` · dev (same leg) | PASS (dev deploy-gated) |
| 21 | R6 | Reading another user's notification is forbidden | unit `test_notifications_read.py::test_reading_another_users_notification_is_forbidden`, `::test_mark_read_foreign_id_is_a_404_and_marks_nothing` · contract `::test_foreign_notification_id_is_indistinguishable_from_missing` · security `::test_v2_foreign_id_404_carries_no_content`, `::test_v1_mark_read_foreign_id_marks_nothing` · dev (same leg) | PASS (dev deploy-gated) |
| 22 | R7 email bounded retries + ops visibility | Successful email delivery is recorded | unit `test_consumer.py::test_successful_email_delivery_is_recorded` · dev (jeopardy leg, email half) | PASS (dev deploy-gated) |
| 23 | R7 | Failing transport exhausts bounded retries | unit `test_consumer.py::test_failing_transport_exhausts_bounded_retries` · dev `::test_reject_all_exhausts_then_ops_resend_sends` | PASS (dev deploy-gated) |
| 24 | R7 | Operations resends a failed delivery | unit `test_ops.py::test_operations_resends_a_failed_delivery` · contract `::test_resend_succeeds_with_audited_attempt`, `::test_resend_state_guards_are_409` · dev (same leg) | PASS (dev deploy-gated) |
| 25 | R7 | Recipient without an email address gets in-app only | unit `test_consumer.py::test_recipient_without_email_gets_in_app_only` · dev `::test_pm_noemail_gets_in_app_only` | PASS (dev deploy-gated) |
| 26 | R8 announced for live UI updates | Created notification is announced | unit `test_events.py::test_create_event_envelope_shape`, `::test_outbox_row_written_in_the_same_transaction`, `test_consumer.py` (outbox rows) — the "connected view shows without reload" half is the **owning UI change** (no screens in this change, design › LLD › UI) | PASS |
| 27 | R8 | Read state change is announced | unit `test_notifications_read.py::test_read_state_change_is_announced`, `test_events.py::test_state_change_envelope_changed_fields_only` | PASS |
| 28 | R9 scoped read-only agent tool | Agent lists the calling user's notifications | unit `test_notifications_read.py::test_list_has_no_recipient_parameter` · security `::test_r9_tool_mapping_returns_only_caller_rows_no_state_change`, `::test_cedar_user_endpoints_carry_no_policy_call` | PASS |
| 29 | R9 | Tool cannot reach another user's data | security `::test_r9_tool_mapping_returns_only_caller_rows_no_state_change`, `::test_v1_list_ignores_filters_naming_another_user` | PASS |

**29/29 scenarios mapped; every mapped test passes** (the dev legs are
deploy-gated and skip cleanly until task 11.1). The two contract tests that
were red in the first run (the contract-conformance pins for defect TEST-N1)
**pass in this re-test** — the contract-conformance suite is fully green.

Supporting contract/security pins (task 9.1/9.2, beyond the scenario matrix):
closed-payload strictness (V-6: `::test_create_with_unknown_attribute_is_rejected_naming_it`,
`::test_create_with_null_where_forbidden_is_rejected`), the required
`Idempotency-Key` + replay (`::test_command_without_idempotency_key_is_400`),
the paging headers + `fields=` allow-lists (`::test_collection_retrieval_carries_paging_headers`,
`::test_fields_selection_and_unknown_attribute`), the merge-patch content type,
the 429 sweep overlap guard (`::test_sweep_trigger_accepted_and_overlap_guard`),
the correlation-id substitution (m-0139), the malformed-id 404 posture, the
email-capture key gate on all three capture ops (TM-1/V-7), the V-2 bound-SQL
pins, the V-3 log-hygiene sentinels, the V-7 secret-scan gate, and the TM-7
component-prefix mismatch (`::test_tm7_component_prefix_mismatch_permanent_reject`,
`::test_tm7_matching_component_is_processed`).

---

## Suites

| Suite | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|
| `services/notifications/tests` (`uv run pytest`, per-package) | **233** (222 + 11 RC-fix tests) | 0 | 0 | ~14 s |
| `simulators/email-capture/tests` | 22 | 0 | 0 | ~1 s |
| `tests/contract/test_notifications_contract.py` (`uv run --with schemathesis pytest`) | **37** | **0** | 0 | ~71 s (combined run below) |
| `tests/contract/test_notifications_email_capture_contract.py` | 20 | 0 | 0 | (same run) |
| `tests/security/test_notifications_security.py` (`uv run pytest`) | 19 | 0 | 0 | ~6 s |
| `tests/integration/test_notifications_dev.py` (default; cloud gate verified) | 0 | 0 | 13 | <1 s |

All six suites re-run green independently at HEAD `c86c35be` (the RC-N1..N5
fix `bad36c32` is an ancestor; no notification-path changes between the two).

The **2 first-run failures** (the honest pins for defect **TEST-N1** — the
Schemathesis conformance case `GET /notificationRule` and the explicit
`::test_event_rule_response_omits_null_sweep_window_days`) **both pass in this
re-test** (37/37) after `5e145c21` omits the null field. The email-capture
conformance `status_code_conformance` exclusion for `POST /_sim/email/reset`
is **lifted** (defect TEST-N2 fixed in `0e4edb50` — the contract now declares
`400 BadRequest` on `resetSimulator`); the generated suite validates the
delivered `MissingIdempotencyKey` 400 like every other op, and the explicit
shape test still pins the 400 body.

**Run the suites as separate pytest processes** (the delivered convention):
`uv run pytest services/notifications/tests simulators/email-capture/tests`,
`uv run --with schemathesis pytest tests/contract/…`, and
`uv run pytest tests/security/test_notifications_security.py` are independent
runs. Combining the security harness with the unit suites in **one** process
collides on the process-wide `galaxy_common.handler.authenticate` injection
(the m-0200 lesson) and fails unrelated unit tests — the delivered
project-management precedent shows the **identical** behavior (18 unit failures
on the combined run), so this is a known baseline limitation, not a defect of
these suites. Each suite is green on its own (the table above).

Gates (all green except where noted):
- `uv run ruff check` on the six new test files: **clean** (the repo-wide
  `ruff check .` is red at HEAD with 208 pre-existing errors — a pre-existing
  condition, not introduced by this change; the new test files add none). At
  the re-test the edited `test_notifications_email_capture_contract.py`
  (exclusion lift) re-passes `ruff check`; its `ruff format --check` diff is
  **pre-existing at HEAD** (verified against the committed version — the
  delivered gate is `ruff check`, which is clean).
- `uv run mypy --strict` per package (the build's invocation): `services/
  notifications/src` **Success (25 files)**, `simulators/email-capture/src`
  **Success (5 files)**. (From the repo root mypy reports only the
  boto3/botocore missing-stub notes, which the services' own
  `[tool.mypy.overrides]` already silence — the per-package run is the
  delivered gate.)
- Redocly lint `contracts/openapi/notifications.yaml` +
  `contracts/openapi/simulators/email-capture.yaml`: **valid** (re-verified at
  the re-test after `0e4edb50`; 0 errors, 0 warnings).
- `npx openspec validate add-notification-service --strict`: **valid**.
- `pip-audit` (uv workspace): **no known vulnerabilities** (the workspace-local
  `galaxy-*` members are not on PyPI — expected).
- `npm audit`: 22 vulnerabilities (1 low, 18 moderate, 3 high) — **all in the
  pinned OpenSpec CLI toolchain** (`@fission-ai/openspec` → `skills` → `tar`),
  pre-existing and untouched by this change (no npm-workspace change). See
  Defects/Observations.
- AsyncAPI `contracts/asyncapi/notifications.yaml`: the current
  `@asyncapi/cli` (6.3.1) reports the governance rule
  `asyncapi3-operation-messages-from-referred-channel` on both publish
  operations — **the same rule flags the delivered `event-hub.yaml` and
  `product-catalog.yaml` identically**, so this is a platform-baseline pattern
  / CLI-version drift, **not a defect of this change** (see Observations).

---

## Coverage

Per changed package (unit suites; the contract + security suites drive the
handlers further — the residual misses are the lazy M2M/registration client
paths and deploy-gated branches):

| Package | Lines % | Threshold | Notes |
|---|---|---|---|
| `notifications` | **88%** (2368 stmts, 294 miss) | 80% ✓ | residual: `m2m.py`, `registration.py`, `announce.py` — lazy boto3/HTTP client paths exercised only against real AWS / deploy-gated legs (re-measured at this regression re-test at HEAD `c86c35be`; the RC-fix modules are at 90–99%: `notify.py` 99%, `repository.py` 96%, `ops.py` 94%, `sweep.py` 92%, `consumer.py` 90%, `notifications.py` 90%) |
| `email_capture_simulator` | **94%** (253 stmts, 16 miss) | 80% ✓ | residual: the lazy secrets client + the `slow`-scenario latency branch |

Both changed packages meet the ≥ 80% line-coverage threshold.

---

## Defects

All three defects are **resolved and verified** in the re-test (this run).

| Id | Severity | Scenario | Repro command | Expected | Observed (first run) | Suspected file | Owner | Status |
|---|---|---|---|---|---|---|---|---|
| TEST-N1 | **major** | (contract conformance — no spec scenario; blocked the required Schemathesis gate) | `uv run --with schemathesis pytest tests/contract/test_notifications_contract.py::test_event_rule_response_omits_null_sweep_window_days -q` | `NotificationRule.sweepWindowDays` is **omitted** for event-triggered rules (the contract schema is `type: integer` — null invalid — and the description says "must be absent for event-triggered rules"; the contract's own seeded-jeopardy example omits it) | `rules.rule_to_response` emitted `"sweepWindowDays": null` for every event-triggered rule (5 of the 6 seed rules) → Schemathesis ST301 "null is not of type integer" on `GET /notificationRule` (and every event-rule read/create/patch response) | `services/notifications/src/notifications/rules.py` (`rule_to_response`) | backend-developer | **RESOLVED** — fix `5e145c21` omits the key when null; both pins green (explicit pin + Schemathesis conformance case `GET /notificationRule`; suite 37/37). Verified in-thread (m-1900 → m-1874 closed) |
| TEST-N2 | minor | (contract conformance — `resetSimulator`) | `uv run --with schemathesis pytest tests/contract/test_notifications_email_capture_contract.py -q` (the generated `POST /_sim/email/reset` without a key) | `resetSimulator` declares a `400 BadRequest` response (it requires `Idempotency-Key`; a missing key is a TMF-shaped 400 `MissingIdempotencyKey` per AGENTS.md §8.2 — as `setSimConfig` already declares) | the contract declared only 200/401/403/500 → Schemathesis "Undocumented status code 400" | `contracts/openapi/simulators/email-capture.yaml` (`/_sim/email/reset` responses) | technical-designer | **RESOLVED** — fix `0e4edb50` declares `400 BadRequest`; the `status_code_conformance` exclusion is lifted and the suite is green (20/20). Verified in-thread (m-1875 closed) |
| TEST-N3 | minor | (contract prose — malformed `{id}`) | `uv run --with schemathesis pytest tests/contract/test_notifications_contract.py::test_malformed_id_is_404_before_any_query -q` (passes; the prose was the mismatch) | the BadRequest prose should match the platform posture: "unknown (or non-UUID) id → 404" (the product-catalog/service-catalog contracts pin exactly this; the delivered router 404s non-UUID segments before any query) | the notifications BadRequest prose listed "a non-UUID path segment" among the **400** examples, contradicting the delivered router (404) and the platform precedent | `contracts/openapi/notifications.yaml` (BadRequest description) | technical-designer | **RESOLVED** — fix `0e4edb50` aligns the prose to the 404 posture. Verified in-thread (m-1875 closed) |

TEST-N1 was the first-run verdict-blocker (major, contract gate). With all
three resolved, no blocker/major defect is open and the contract-conformance
gate is green.

### Code-review findings (RC-N1..N5) — resolved and regression-verified

The code review (`factory/review-code.md`, CHANGES_REQUESTED at `4cb8fc9e`)
raised five findings, all owned by backend-developer; all fixed in `bad36c32`
and independently regression-verified in this run (per-fix pins above):

| Id | Severity | Finding | Fix | Regression pin(s) | Status |
|---|---|---|---|---|---|
| RC-N1 | major | N+1 DSQL sibling transactions on `GET /notification` (up to 1001 per request) | mirror `delivery_last_error` to the in-app sibling; build `emailDelivery` from the in-app row | `test_list_page_issues_exactly_one_notification_query_plus_count` | **RESOLVED** (m-1938) |
| RC-N2 | major | email deliveries can stick at `pending` forever after a crash between commit and send (no recovery path; spec R7's resend guarantee does not reach that state) | bounded recovery sender `notify.recover_pending_sends` on all three stranding paths (consumer duplicate, consumer reprocess, sweep checkpoint-skip); exhaustion → `failed` → audited resend | `test_crash_between_commit_and_send_redelivery_recovers_pending_email`, `test_dedup_skip_reprocess_recovers_stranded_pending_email`, `test_checkpoint_skip_recovers_stranded_pending_email`, `test_recovery_never_touches_sent_or_failed_rows`, `test_recovery_continues_the_attempt_numbering`, `test_recovery_exhaustion_marks_failed_for_the_audited_resend`, `test_list_pending_email_rows_returns_only_stranded_rows` | **RESOLVED** (m-1939) |
| RC-N3 | minor | seeded task rules declare an email channel that can never fire | the two task rules declare `channels: ["in-app"]` | `test_task_rules_declare_in_app_only` | **RESOLVED** (m-1941) |
| RC-N4 | minor | N+1 attempt queries on `GET /notificationDelivery` | batched attempt fetch per page (`WHERE delivery_id IN (...)`) | `test_delivery_list_batches_the_attempt_fetch`, `test_list_attempts_for_deliveries_batches_the_page` | **RESOLVED** (m-1940) |
| RC-N5 | minor (nit bundle) | per-attempt `Metrics.add_dimension` misuse; hardcoded `us-east-2` in lazy clients; production `assert` in `ops.py`; misleading `tasks_notified` metric | dimensions dropped, `config.aws_region()`, TMF error instead of assert, metric renamed | covered by the full suites (no test-surface change) | **RESOLVED** (m-1942) |

The RC-N2 design gap (the state machine had no transition out of a stuck
pending) is recorded for the technical-designer's next design touch — the
implementation's recovery leg (pending → sent/failed via the bounded send) is
the delivered behavior; no test action.

### Task 9.3 defects (2026-12-23 — OPEN, owned outside the tests-only scope)

| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Owner | Board |
|---|---|---|---|---|---|---|---|---|
| m-2704 | **major** | R4 "Unresolved specifier produces no notification and is recorded" (dev leg `test_unresolved_specifier_recorded_and_listed`) | `GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_notifications_dev.py::test_unresolved_specifier_recorded_and_listed -q` | the consumer's projectPm order read 404s → `get_json` returns None ("no one") → the unresolved resolution is recorded and the message acks | `_UrllibTransport.get` raises `HTTPError` on the 404 (urlopen raises on 4xx/5xx); `get_json`'s generic `except` retries then raises `ResolutionSourceDownError`; the message fails transiently → DLQ; the resolution is never recorded. The 4xx→None branch is dead code in production | `services/notifications/src/notifications/resolution.py` (`_UrllibTransport.get`) | backend-developer | m-2704 |
| m-2705 | **major** | R4/R7/R8 dev legs (jeopardy / PO-sent / pm-noemail / sweep / reject-all / correlation / mark-read) | `GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_notifications_dev.py -q -rs` | the fixture users resolve through identity-access so the email/in-app legs run | the five fixture users are absent from the `identity_user` mirror (only admin + pm seeded); identity-access has no user-creation API, so the legs `pytest.skip` ("not mirrored") | `infra/lambda/seed/src/galaxy_seed/seed.py` / `infra/lib/identity-stack.ts` (deploy-stage seeding) | devops-engineer | m-2705 |

Both are **open** and block the 9.3 exit criteria. m-2704 is a genuine product
defect that only real AWS exposed (the unit/contract suites inject a fake
transport); m-2705 is the m-1876/m-1903 deploy-stage provisioning gap. Neither
is fixable within the tests-only write scope, so both are reported to their
owners rather than worked around.

### Observations (not defects of this change)

- **AsyncAPI governance rule** (`asyncapi3-operation-messages-from-referred-channel`):
  the current `@asyncapi/cli` 6.3.1 flags `notifications.yaml` (both publish
  operations) — and **identically flags the delivered `event-hub.yaml` and
  `product-catalog.yaml`**. This is a platform-baseline pattern / CLI-version
  drift from the build-stage run, not a defect introduced here. Routed to the
  contract owners / factory as a platform-wide item (the operations reference
  `#/components/messages/…` while the channels reference the same components
  messages — the rule wants the operation message to resolve through the
  channel). No action for this change.
- **npm audit (22 vulns)**: all in the pinned OpenSpec CLI toolchain
  (`@fission-ai/openspec` → `skills` → `tar`, the 3 highs). Pre-existing; this
  change touches no npm workspace. Fixing requires bumping the pinned OpenSpec
  version — a separate dependency-bump change, out of scope here.
- **m-1847** (build-stage, recorded in factory log §9): the design's DDL block
  omits `notification.recipient_email`, which the contract's
  `NotificationDelivery.recipientEmail` requires; migration `0004` adds it
  (contract-consistent reading). Carried for the technical-designer's next
  design touch — not a test defect.

---

## Agent evals

No agent/MCP group in this change (design › LLD: the AgentCore Gateway baseline
is unbuilt roadmap #8; `agents/` does not exist). R9 is delivered at the
contract + endpoint level and verified by tasks 4.2 + 9.2 (the
`list_my_notifications` mapping is a pure `GET /notification` whose scoping is
structural). The five `list_my_notifications` eval cases + the gateway-target
registration (V-4) **carry to roadmap #8/#13** (see Carry-forwards). No evals
to run here.

---

## Carry-forwards (recorded per task 9.4 — not this stage's to fix)

1. **V-4 — gateway allowlist**: the AgentCore Gateway target for notifications
   must expose **exactly** `GET /notification` (no rule/ops/resend/sweep
   operation becomes a tool). Lands with roadmap #8
   `add-agent-runtime-and-mcp-gateway` / #13 `add-project-status-agent`.
2. **Five `list_my_notifications` eval cases** (design › MCP and agents):
   tool-choice, authorization refusal, prompt-injection resistance, no-side-
   effects, cross-user scoping. Land with roadmap #13.
3. **AppSync per-user subscription-auth precondition** (TM-6, m-1628/m-1630):
   the shared events API key is publish-side/Lambda only; the **subscription-
   side** per-user auth is a hard precondition for the owning Studio/Portal
   UI change (the bell/notification-list surfaces). This change's publish is
   fail-open (D7) and verified no-op-without-config.
4. **User-provisioning gap for the dev suite (board m-1876 — answered,
   deploy-stage action)**: the design › Test design hooks assume the fixture
   users (`pm-1`/`pm-2`/`pm-3`/`ops-1`/`pm-noemail`) carry email addresses
   "on file" in identity-access, but the delivered identity-access surface has
   **no user-creation API** (`/user` is a read-only directory mirror +
   deactivate). The dev suite (9.3) provisions the users through the Cognito
   admin API and **skips the email-dependent legs with a specific reason**
   until the mirror exposes them. **Disposition (technical-designer, m-1903):**
   the permanent fix is **(b) seed-time fixture users in the identity stack**
   (the deploy stage adds the five fixture users with their emails to the
   identity seed, so the emails land in the identity-access `user` resource);
   the suite's Cognito-admin provisioning is endorsed as the correct interim.
   Deploy-stage action item — 9.3 stays deploy-gated; no test action.
5. **Real-Cedar leg (deploy-gated)**: the notifications Identity policies
   (`manageNotificationRules`, `operateNotifications`) land with task 8.2; the
   real-Cedar-engine verification of the deployed policy set (the
   `cedarpy`-based leg, the project-management precedent) runs after that
   deploy. This stage pins the scripted-decision legs (403 no-data, 503
   fail-closed, no-policy-on-user-endpoints) now.
6. **Deploy-gated dev legs (9.3)**: the 13 cloud-marked legs in
   `tests/integration/test_notifications_dev.py` run after task 11.1
   (`GALAXY_RUN_CLOUD_TESTS=1`). They are implemented and skip cleanly; the
   deploy stage runs them and iterates on any live-state/IAM findings (the
   m-1423/m-1437 precedent).

---

## Verdict rationale

Every one of the 29 spec-delta scenarios has at least one **passing** test
(29/29), coverage is ≥ 80% on both changed packages (88% / 94%), and the
lint / mypy / Redocly / openspec-validate / pip-audit gates are green. The
first-run blocker (the required Schemathesis contract-conformance suite with
two red pins for the major defect TEST-N1) is resolved: `5e145c21` omits the
null `sweepWindowDays`, both pins pass, the suite is 37/37, the email-capture
conformance exclusion is lifted (TEST-N2, `0e4edb50`), the TEST-N3 prose is
aligned, and the security + unit suites re-run green as the regression
(19 + 244). **Regression re-test after the code-review fixes (this run):**
`bad36c32` (RC-N1..N5) landed; every suite re-ran green independently at HEAD
(233 unit + 19 security + 57 contract + 22 simulator), both red-line
regression pins pass (exactly-one-page-query; stranded-pending recovery on
the consumer duplicate path, the consumer reprocess path and the sweep
checkpoint-skip leg), and the RC-fix modules measure 90–99% coverage. Per the
verdict rules (PASS requires all suites green and no open blocker/major
defect), the test-hardening verdict (9.1/9.2/9.4) was **PASS**.

**Task 9.3 (this run) changes the stage verdict to CHANGES_REQUESTED.** The
real-AWS suite was run against the deployed stack after the m-2693 fix and is
**not green** (1 failed, 4 passed, 8 skipped). Two **open major** defects block
it, both owned outside the tests-only write scope: **m-2704** (backend-developer
— `resolution.py` `_UrllibTransport` raises `HTTPError` on 4xx, so the "no one"
resolution path is unreachable and the unresolved-specifier scenario fails — a
genuine product defect only real AWS exposed) and **m-2705** (devops-engineer —
the five fixture users are not seeded into the identity-access mirror, so the
email/in-app legs skip; the m-1876/m-1903 deploy-stage action). Per the verdict
rules (PASS requires all suites green and **no open blocker/major defect**), the
stage verdict is **CHANGES_REQUESTED**: the two defects must land (backend
fixes the transport + adds a regression pin; devops seeds the fixture users),
then the suite's `fixture_users` is adjusted (tests-only) and 9.3 re-runs to
green. Task 9.3 is **not ticked** until then.