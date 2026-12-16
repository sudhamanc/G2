# Test report: add-notification-service

Verdict: **FAIL — CHANGES_REQUESTED** (one **major** defect blocks the required
Schemathesis contract-conformance gate; two **minor** contract defects; every
spec-delta scenario otherwise has a passing test, coverage ≥ 80% on both
changed packages, and all non-conformance gates are green)
Run: 2026-12-16 08:54 UTC · git `4838b596` (build committed on main; this stage
wrote/independently verified **tests only — no production code was modified**)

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
deploy-gated and skip cleanly until task 11.1). The two red tests in the
contract suite (below) are **not** spec-scenario tests — they are the
contract-conformance pins for defect TEST-N1.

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
| `services/notifications/tests` (`uv run pytest`, per-package) | 222 | 0 | 0 | ~12 s |
| `simulators/email-capture/tests` | 22 | 0 | 0 | ~1 s |
| `tests/contract/test_notifications_contract.py` (`uv run --with schemathesis pytest`) | 35 | **2** | 0 | ~56 s |
| `tests/contract/test_notifications_email_capture_contract.py` | 20 | 0 | 0 | (same run) |
| `tests/security/test_notifications_security.py` (`uv run pytest`) | 19 | 0 | 0 | ~23 s |
| `tests/integration/test_notifications_dev.py` (default; cloud gate verified) | 0 | 0 | 13 | <1 s |

The **2 failures** are the honest pins for defect **TEST-N1** (both the
Schemathesis conformance case `GET /notificationRule` and the explicit
`::test_event_rule_response_omits_null_sweep_window_days` reproduce the same
null-`sweepWindowDays` schema violation). They stay red until the
implementation omits the field; they will go green on the fix re-test. The
email-capture conformance excludes `status_code_conformance` for
`POST /_sim/email/reset` only (defect TEST-N2, the TEST-IS-2 precedent) — the
delivered 400 is pinned by the explicit shape test.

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
  condition, not introduced by this change; the new test files add none).
- `uv run mypy --strict` per package (the build's invocation): `services/
  notifications/src` **Success (25 files)**, `simulators/email-capture/src`
  **Success (5 files)**. (From the repo root mypy reports only the
  boto3/botocore missing-stub notes, which the services' own
  `[tool.mypy.overrides]` already silence — the per-package run is the
  delivered gate.)
- Redocly lint `contracts/openapi/notifications.yaml` +
  `contracts/openapi/simulators/email-capture.yaml`: **valid** (0 errors,
  0 warnings, 1 info).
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
| `notifications` | **87.6%** (2318 stmts, 287 miss) | 80% ✓ | residual: `m2m.py` (60%), `registration.py` (67%), `announce.py` (74%) — lazy boto3/HTTP client paths exercised only against real AWS / deploy-gated legs |
| `email_capture_simulator` | **93.7%** (253 stmts, 16 miss) | 80% ✓ | residual: the lazy secrets client + the `slow`-scenario latency branch |

Both changed packages meet the ≥ 80% line-coverage threshold.

---

## Defects

| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Owner |
|---|---|---|---|---|---|---|---|
| TEST-N1 | **major** | (contract conformance — no spec scenario; blocks the required Schemathesis gate) | `uv run --with schemathesis pytest tests/contract/test_notifications_contract.py::test_event_rule_response_omits_null_sweep_window_days -q` | `NotificationRule.sweepWindowDays` is **omitted** for event-triggered rules (the contract schema is `type: integer` — null invalid — and the description says "must be absent for event-triggered rules"; the contract's own seeded-jeopardy example omits it) | `rules.rule_to_response` emits `"sweepWindowDays": null` for every event-triggered rule (5 of the 6 seed rules) → Schemathesis ST301 "null is not of type integer" on `GET /notificationRule` (and every event-rule read/create/patch response) | `services/notifications/src/notifications/rules.py` (`rule_to_response`) | backend-developer |
| TEST-N2 | minor | (contract conformance — `resetSimulator`) | `uv run --with schemathesis pytest tests/contract/test_notifications_email_capture_contract.py -q` (the generated `POST /_sim/email/reset` without a key) | `resetSimulator` declares a `400 BadRequest` response (it requires `Idempotency-Key`; a missing key is a TMF-shaped 400 `MissingIdempotencyKey` per AGENTS.md §8.2 — as `setSimConfig` already declares) | the contract declares only 200/401/403/500 → Schemathesis "Undocumented status code 400" | `contracts/openapi/simulators/email-capture.yaml` (`/​_sim/email/reset` responses) | technical-designer |
| TEST-N3 | minor | (contract prose — malformed `{id}`) | `uv run --with schemathesis pytest tests/contract/test_notifications_contract.py::test_malformed_id_is_404_before_any_query -q` (passes; the prose is the mismatch) | the BadRequest prose should match the platform posture: "unknown (or non-UUID) id → 404" (the product-catalog/service-catalog contracts pin exactly this; the delivered router 404s non-UUID segments before any query) | the notifications BadRequest prose lists "a non-UUID path segment" among the **400** examples, contradicting the delivered router (404) and the platform precedent | `contracts/openapi/notifications.yaml` (BadRequest description) | technical-designer |

**TEST-N1 is the verdict-blocker.** It is a one-line fix (omit the key when
null), but it breaks schema conformance on the primary resource for the
majority of seed rules and fails the required contract gate — classified
**major**. TEST-N2/N3 are contract-prose/declaration gaps (the delivered
runtime behaviour is correct in both cases); they do not block on their own
but should land with the same fix cycle.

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
4. **User-provisioning gap for the dev suite (new — board-tracked)**: the
   design › Test design hooks assume the fixture users (`pm-1`/`pm-2`/`pm-3`/
   `ops-1`/`pm-noemail`) carry email addresses "on file" in identity-access,
   but the delivered identity-access surface has **no user-creation API**
   (`/user` is a read-only directory mirror + deactivate; the `identity_user`
   mirror is populated by the identity seed at deploy time). The dev suite
   (9.3) provisions the users through the Cognito admin API and **skips the
   email-dependent legs with a specific reason** until the mirror exposes them.
   Raised for the deploy stage / design › Test design hooks owner to resolve
   (a user-provisioning path, or seed-time fixture users).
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
(29/29), coverage is ≥ 80% on both changed packages (87.6% / 93.7%), and the
lint / mypy / Redocly / openspec-validate / pip-audit gates are green. The
verdict is **not PASS** because the required Schemathesis contract-conformance
suite has two red tests, both honest pins for the single **major** defect
TEST-N1 (null `sweepWindowDays` violates the contract schema on the primary
resource). Per the verdict rules (PASS requires all suites green and no open
blocker/major defect), the stage returns **CHANGES_REQUESTED** to
backend-developer for TEST-N1 (one-line fix in `rule_to_response`), with
TEST-N2/N3 (minor, technical-designer) landing in the same cycle. On the
fix re-test: the two contract tests go green, and the full contract +
security + unit suites re-run as the regression.