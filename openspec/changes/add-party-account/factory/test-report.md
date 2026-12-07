# Test report: add-party-account

Verdict: **CHANGES_REQUESTED**
Run: 2026-12-07T05:50:00Z · git 5c2f8f6 (branch `change/add-party-account`)

The test-hardening deliverables are complete — contract, security and real-AWS
integration suites written; the scenario→test traceability matrix covers **all
39 spec-delta scenarios**; coverage is **≥80%** on both changed packages; the
dependency audits run clean-or-justified. The verdict is **CHANGES_REQUESTED**
(not PASS) because the Schemathesis contract gate — task 9.1's explicit exit
criterion — is **red on two genuine production defects** the suite correctly
caught (null-emission, empty-filter acceptance), plus a third defect the
security suite pinned (admin/M2M collection-filter 403). None is a test defect;
all are backend fixes. Details in §Defects. The cross-path idempotency question
(m-0331 build-2) is a spec-vs-design conflict raised for factory arbitration.

---

## 1. Verdict rationale

| Criterion | State |
|---|---|
| Every scenario has ≥1 automated test | **Yes** — all 39 mapped (§2) |
| All suites green | **No** — contract suite 55 pass / **4 fail** (defects test-1, test-2); security 21 pass / 2 xfail (defects pinned); unit 198 pass |
| Coverage ≥80% on changed packages | **Yes** — party_account 92%, party_simulator 91% (§4) |
| No open blocker/major defects | **No** — test-1 (major) open |
| Audits clean or justified | **Yes** — pip-audit clean; npm audit pre-existing dev-tool risk, justified (§6) |

The 4 contract failures are **production defects**, not test defects: the
handler emits `null` for optional attributes the contract declares non-nullable
(ST108) and accepts empty filter values that violate `minLength: 1` (ST201).
They must be fixed before the contract gate can go green.

---

## 2. Traceability matrix (all 39 spec-delta scenarios)

Result key: **U** = developer unit test (pass), **C** = contract test (pass),
**S** = security test (pass), **I** = real-AWS integration (written, **pending
deploy** — task 11.1), **X** = xfail pinning a defect/open question.

### 2.1 `party-account` — 28 scenarios

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 1 | References resolvable | Resolve a customer by external id | U `test_resolution.py::test_resolve_reference_by_external_id_admin`; C `test_party_account_contract.py::test_resolve_reference_by_external_id_shapes`; I leg1 | U/C pass; I pending |
| 2 | References resolvable | Resolve a billing account by external id | U `test_resolution.py::…_admin`; C `…_shapes`; I leg1 | U/C pass; I pending |
| 3 | References resolvable | Resolve a party role by external id | U `test_resolution.py::…_admin`; C `…_shapes`; I leg1 | U/C pass; I pending |
| 4 | References resolvable | Unknown reference is reported, not guessed | U `test_resolution.py::test_resolve_reference_unknown_external_id_is_404_naming_it`; C `test_unknown_external_id_is_404_naming_the_id`; I leg1 | U/C pass; I pending |
| 5 | References resolvable | Collection retrieval reports totals and honors field selection | U `test_reads.py::test_customer_collection_paging_and_headers`, `…_fields_selection`; C `test_collection_paging_headers_and_fields_selection`, `test_unknown_fields_attribute_is_400` | U/C pass |
| 6 | References resolvable | Unauthenticated lookup is rejected | U `test_reads.py::test_unauthenticated_lookup_is_rejected_with_tmf_401`; C `test_unauthenticated_request_is_rejected_with_tmf_401` | U/C pass |
| 7 | Interactions recorded | Interaction is linked to an order | U `test_interactions_sync_runs.py::test_interaction_recorded_with_order_linked`, `…_retrievable_by_party_and_by_order`; C `test_interaction_linked_to_order_retrievable_by_party_and_order`; I leg5 | U/C pass; I pending |
| 8 | Interactions recorded | Duplicate interaction submission is idempotent | U `test_interactions_sync_runs.py::test_duplicate_interaction_key_is_idempotent`; C `test_duplicate_interaction_key_returns_the_original_result`; I leg4 | U/C pass; I pending |
| 9 | Interactions recorded | Invalid interaction payload is rejected | U `test_interactions_sync_runs.py::test_unknown_interaction_type_is_400`, `…_missing_party_reference_is_400`; C `test_unknown_interaction_type_is_400`, `test_missing_party_reference_is_400`, `test_closed_payload_unknown_key_is_400_naming_it` | U/C pass |
| 10 | Interactions recorded | Caller without recording permission is forbidden | U `test_interactions_sync_runs.py::test_pm_recording_is_403_and_no_row_recorded`; S `test_d_non_order_operations_recording_is_403_no_row`; C `test_caller_without_recording_permission_is_forbidden`; I leg5 | U/S/C pass; I pending |
| 11 | Interactions recorded | Async recording shares the idempotent handler | U `test_consumer.py::test_duplicate_queue_key_records_one_interaction`; S `test_f_duplicate_queue_key_records_one_interaction` (queue-path dedupe, **pass**); S `test_f_cross_path_sync_then_queue_same_key_one_interaction` (**X** — literal sync→queue scenario, m-0331 build-2) | Queue-path/sync-REST dedupe pass; **cross-path literal scenario X pending m-0331 arbitration** |
| 12 | Reference data current | On-demand refresh picks up a renamed customer | U `test_sync.py::test_on_demand_scope_limits_upserts_to_one_customer`; C `test_on_demand_refresh_picks_up_a_renamed_customer`; I leg6 | U/C pass; I pending |
| 13 | Reference data current | Scheduled sync picks up a new customer | U `test_sync_entry.py::test_scheduled_sweep_runs_the_sync_routine`; C `test_scheduled_sync_picks_up_a_new_customer`; I leg6 | U/C pass; I pending |
| 14 | Reference data current | Source-of-truth failure keeps last-known-good and records the failure | U `test_sync.py::test_pull_failure_touches_no_projection_row`, `test_interactions_sync_runs.py::test_failed_source_returns_the_failed_record_with_200`; C `test_source_outage_records_a_failed_run_and_keeps_last_known_good`; I leg7 | U/C pass; I pending |
| 15 | Reference data current | Staleness is detectable | U `test_domain.py::test_match_resolved_last_synced_none_is_null`; C `test_staleness_is_detectable`; I leg1 | U/C pass; I pending |
| 16 | Reference data current | Duplicate refresh trigger is idempotent | U `test_interactions_sync_runs.py::test_duplicate_trigger_key_runs_one_sync`; C `test_duplicate_trigger_key_runs_one_sync`; I leg4 | U/C pass; I pending |
| 17 | Reference data current | Non-admin cannot trigger a refresh | U `test_interactions_sync_runs.py::test_non_admin_trigger_is_403_and_no_sync_run_started`; S `test_d_non_admin_trigger_is_403_no_run`; C `test_non_admin_cannot_trigger_a_refresh` | U/S/C pass |
| 18 | Resolution explicit reporting | Order intake resolves billing account | U `test_resolution.py::test_resolves_one_party_and_one_billing_account`, `test_domain.py::test_match_exactly_one_resolves_with_system_of_record_and_timestamp`; C `test_resolution_result_shape`; I leg3 | U/C pass; I pending |
| 19 | Resolution explicit reporting | Unresolvable references are reported, not guessed | U `test_resolution.py::test_unresolvable_references_are_reported_not_guessed`, `…_ambiguous_reference_is_reported_ambiguous`; C `test_unresolved_references_reported_not_guessed`; I leg3 | U/C pass; I pending |
| 20 | Resolution explicit reporting | Async resolution with the same key returns the original result | U `test_resolution.py::test_duplicate_resolution_key_returns_the_original_result` (sync-REST), `test_consumer.py::test_resolve_party_context_dispatched` (queue dispatch); C `test_duplicate_resolution_key_returns_the_original_result` | Sync-REST dedupe + queue dispatch pass; **cross-path literal scenario shares the m-0331 build-2 conflict** (root cause identical to #11) |
| 21 | Resolution explicit reporting | Invalid resolution request is rejected | U `test_resolution.py::test_malformed_reference_is_400_naming_it`, `…_unknown_key_is_400_closed_payload`, `…_missing_body_is_400`; C `test_malformed_resolution_reference_is_400_naming_it`, `test_closed_payload_unknown_key_is_400_naming_it` | U/C pass |
| 22 | Resolution explicit reporting | Unauthenticated resolution is rejected | U `test_reads.py::test_unauthenticated_lookup_is_rejected_with_tmf_401` (router wiring); C `test_unauthenticated_request_is_rejected_with_tmf_401` (POST resolvePartyContext) | U/C pass |
| 23 | PM sees only assigned | PM collection query returns only assigned customers | U `test_reads.py::test_pm_collection_sees_only_assigned_customers`; S `test_c_pm_collection_returns_only_assigned_customers`; I leg2 | U/S pass; I pending |
| 24 | PM sees only assigned | PM direct request for an unassigned customer is forbidden | U `test_reads.py::test_pm_direct_request_for_unassigned_customer_is_403_no_data`, `test_resolution.py::test_resolve_reference_pm_assigned_allowed_pm_unassigned_403`; S `test_a_unassigned_pm_resolve_reference_403_no_item_data`, `test_a_unassigned_pm_direct_get_customer_403_no_item_data`, `test_real_cedar_named_client_permit_and_pm_scoping`; I leg2 | U/S pass; I pending |
| 25 | PM sees only assigned | Admin sees all customers | U `test_reads.py::test_admin_sees_all_customers`; S `test_c_admin_sees_all_customers`; C `test_admin_sees_all_customers`; I leg2 | U/S/C pass; I pending |
| 26 | Party-role events | New party role publishes a create event | U `test_events.py::test_create_event_spec_subject_and_no_orderid`, `…_write_create_event_inserts_the_outbox_row`, `test_sync.py::test_new_party_role_writes_create_event_in_same_transaction`; I leg8 | U pass; I (event leg) pending |
| 27 | Party-role events | Changed party role attributes publish an attribute-change event | U `test_events.py::test_attribute_change_event_spec_carries_id_and_changed_characteristics`, `test_sync.py::test_changed_attributes_write_attribute_change_event`; I leg8 | U pass; I (event leg) pending |
| 28 | No customer/account events | Customer rename publishes no hub event | U `test_events.py::test_no_event_spec_exists_for_customer_or_account`, `test_sync.py::test_customer_and_account_changes_publish_no_events`; I leg8 | U pass; I (event leg) pending |

### 2.2 `simulators` — 11 scenarios

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 29 | Simulator is source of truth | Seeded customer is resolvable by external id | U `simulators/party/tests/test_data_api.py::test_seeded_customer_resolvable_by_external_id`; I leg9 | U pass; I pending |
| 30 | Simulator is source of truth | Rename is reflected in subsequent lookups | U `test_data_api.py::test_rename_reflected_in_subsequent_lookups`; I leg9 | U pass; I pending |
| 31 | Simulator is source of truth | Created customer is retrievable | U `test_data_api.py::test_created_customer_retrievable`; I leg9, leg6 | U pass; I pending |
| 32 | Simulator is source of truth | Deployed API matches the published description | Contract lint (task 1.1, Redocly exit 0) + I leg9 exercises each endpoint. Per design §13 the simulator contract is **linted, not Schemathesis-tested** (it is exercised by the integration tests). | Lint pass; I pending |
| 33 | Configurable behavior | Down scenario makes reference lookups fail | U `test_data_api.py::test_down_scenario_makes_lookups_fail`; I leg9, leg7 | U pass; I pending |
| 34 | Configurable behavior | Stale-data scenario serves outdated records | U `test_data_api.py::test_stale_data_serves_outdated_records`; I leg9 | U pass; I pending |
| 35 | Configurable behavior | Live scenario switch during a run | U `test_data_api.py::test_live_scenario_switch_during_a_run`; I leg9 | U pass; I pending |
| 36 | Configurable behavior | Invalid configuration is rejected | U `test_control_api.py::test_failure_rate_out_of_range_is_400_previous_kept`, `…_negative_latency_is_400_previous_kept`, `…_unknown_scenario_is_400`; I leg9 | U pass; I pending |
| 37 | Control API admin-protected | Unauthenticated caller is rejected | U `test_control_api.py::test_unauthenticated_caller_is_rejected`; I leg9 | U pass; I pending |
| 38 | Control API admin-protected | Caller without the admin role is forbidden | U `test_control_api.py::test_caller_without_admin_role_is_forbidden`; I leg9 | U pass; I pending |
| 39 | Control API admin-protected | Admin is authorized | U `test_control_api.py::test_admin_is_authorized`; I leg9 | U pass; I pending |

**Coverage of the matrix:** every one of the 39 scenarios maps to ≥1 passing
local test (unit/contract/security). The real-AWS integration legs (I) are
written and skip-by-default; they run after the deploy (task 11.1). The two
cross-path idempotency scenarios (#11 literal, #20 literal) are the subject of
the m-0331 build-2 arbitration (§5).

---

## 3. Suite results

| Suite | Command | Passed | Failed | Skipped | Xfailed | Duration |
|---|---|---|---|---|---|---|
| party-account unit | `uv run pytest services/party-account/tests -q` | 160 | 0 | 0 | 0 | ~10s |
| party simulator unit | `uv run pytest simulators/party/tests -q` | 38 | 0 | 0 | 0 | ~4s |
| Contract (Schemathesis) | `uv run --with schemathesis pytest tests/contract/test_party_account_contract.py -q` | 55 | **4** | 0 | 0 | ~10s |
| Security (no cedarpy) | `uv run pytest tests/security/test_party_account_security.py -q` | 20 | 0 | 1 | 2 | ~1s |
| Security (real Cedar) | `uv run --with cedarpy pytest tests/security/test_party_account_security.py -q` | 21 | 0 | 0 | 2 | ~1s |
| Real-AWS integration | `uv run pytest tests/integration/test_party_account_dev.py -q` | 0 | 0 | 9 (cloud) | 0 | — |

The 4 contract failures are the Schemathesis conformance test on 4 operations,
all attributable to defects test-1 (null-emission, 2 ops) and test-2
(empty-filter, 2 ops) — see §Defects. The 2 security xfails pin defect test-3
(admin-filter) and the m-0331 build-2 cross-path question. The 1 security skip
is the real-Cedar-engine test when `cedarpy` is absent (it passes with
`uv run --with cedarpy`).

---

## 4. Coverage (changed packages, threshold 80% lines)

| Package | Lines % | Notes |
|---|---|---|
| `party_account` | **92%** (1208 stmts, 101 miss) | 160 unit tests; every module ≥83% (deps.py 83%, source_client.py 85%, sync_runs.py 85%, events.py 89%, repository.py 91%, resolution.py 91%, sync.py 91%, reads.py 92%, router.py 93%, interactions.py 94%, consumer.py 95%, config.py 94%, m2m.py 98%, domain.py 99%, sync_entry.py 100%) |
| `party_simulator` | **91%** (474 stmts, 41 miss) | 38 unit tests; router.py 93%, store.py 97%, seed.py 92%, domain.py 86%, config.py 93%, deps.py 62% (seam module — lazy-client branches) |

Both changed packages exceed the 80% threshold. (Measured on the developer unit
suites, the primary coverage source; the contract/security suites add further
exercise of `party_account`.)

---

## 5. m-0331 review-request — answers (backend-developer's 7 risky spots + the 2 flagged)

Posted in-thread on the board (m-0331). Summary:

1. **repository.py upsert race conversion (= build-3, "upsert vs real DSQL").**
   The concern is **valid and is a defect (test-4, minor).** `_upsert` catches
   `psycopg.errors.UniqueViolation` and runs the UPDATE **in the same
   transaction**. Real DSQL/Postgres **aborts the transaction** on a constraint
   violation (SQLSTATE 23505), so the follow-up UPDATE would raise
   `InFailedSqlTransaction` (25P02) — the same-transaction conversion does not
   work in production. The unit test passes only because the in-memory fake does
   not abort. The `db.transaction` OCC-retry covers serialization errors
   (40001/OC000), **not** 23505, so the race is not retried. Impact is bounded
   (the race needs two concurrent syncs upserting the same reference; on failure
   the sync-run records the failure and the next schedule retries — last-known-
   good intact), but the design §2 race handling does not actually function.
   **Recommendation:** convert to an OCC-retry — catch `UniqueViolation` at the
   transaction boundary, roll back, and retry the batch transaction (the retry's
   SELECT finds the row → UPDATE path); or `INSERT … ON CONFLICT … DO UPDATE` if
   DSQL supports it (verify against the DSQL docs — do not assume). Owner:
   backend-developer.
2. **Cross-path idempotency (= build-2).** The spec scenario "Async recording
   shares the idempotent handler" (and its resolution twin) literally requires
   **sync-then-queue** dedupe (same key → one side effect). The delivered
   implementation scopes idempotency keys per principal (queue-path principal is
   `"anonymous"`, sync-REST is the real caller), so **a sync key and a queue key
   never collide** (threat-model TM-PA-03 / design §5) — the literal scenario is
   **not** satisfied; queue-path dedupe (two queue messages, same key → one side
   effect) **is** satisfied and tested. This is a **spec-vs-design conflict**,
   not a simple bug. Pinned as `xfail` (strict) in the security suite. **My
   recommendation:** the principal-scoped key is a sound, delivered security
   invariant (T-11 cross-principal replay prevention); cross-path dedupe is not
   cleanly achievable without either a spoofable caller principal on the queue
   message or weakening key scoping. So I lean toward **rewording the spec
   scenario to the queue-path dedupe** it actually specifies (owner:
   product-analyst, via the factory) — but the spec is the oracle, so this needs
   the factory's arbitration. If the factory rules the literal scenario must
   hold, the implementation/design must change (owner: backend-developer +
   technical-designer). **Decision requested from the factory.**
3. **Cedar gate separation.** Verified correct: `record_interaction` /
   `trigger_reference_sync` cores are separated from the `authorize()` gates, so
   the queue path runs no Cedar step (TM-PA-02); REST entries call `authorize()`
   then the core. The authorize-before-validation ordering in
   `create_party_interaction` is correct (the gate fires before any work). The
   security suite pins this with the real-Cedar engine (`cedarpy`) and the
   faithful deployed-policy fake.
4. **reads.py row-filter.** Verified: collection decision once + PM row-filter
   (ICA-09); per-item decision for direct items (TM-PA-01). The real-Cedar test
   confirms the named-Client permit (product-ordering M2M allowed, **any other
   Client denied**) and the PM record scoping. **But see defect test-3** — the
   `_reject_unassigned_filter` call is unconditional, so admin/M2M collection
   *filters* wrongly 403.
5. **source_client.py.** Verified: fixed `PARTY_SYSTEM_BASE_URL` only (no SSRF
   surface, T-7); `SourceUnavailableError` mapping covered by unit + contract
   (failed-sync-run leg).
6. **m2m.py.** Verified: the sentinel caplog test asserts the secret and token
   appear in no log record (T-8); the security suite re-pins it
   (`test_e_sentinel_secret_never_leaks_on_token_exchange_failure`) and the
   outbox `assert_no_secrets` guard (`test_e_outbox_write_guards_against_secrets`).
7. **Party simulator data API unauthenticated + mutable.** Confirmed as designed
   (D8, accepted risk T-6 — demo infrastructure, seeded records only); the
   control API is admin-gated (scenarios 37-39). No action.

**Known contract gap (m-0324, SyncRunTrigger):** now **closed** — commit b03310f
added `additionalProperties: false` to `SyncRunTrigger` (technical-designer
answer m-0332). My contract test pins the closed payload regardless.

---

## 6. Dependency audits (AGENTS.md §8.6 / task 9.4)

- **pip-audit** (`uv run --with pip-audit pip-audit`): **No known
  vulnerabilities found.** The listed "skip reasons" are the repo's own local
  `galaxy-*` workspace packages (not on PyPI) — expected, not vulnerabilities.
- **npm audit**: **22 vulnerabilities (1 low, 18 moderate, 3 high)**, all in
  `tar`, reached only via `skills` → `@fission-ai/openspec@2.3.0` — a **dev
  tool**, not shipped runtime code. These are **pre-existing**: this change did
  not modify `package.json`/`package-lock.json` (last touched `b238a1f`, before
  the change). The only remediation `npm audit` offers is
  `npm audit fix --force`, which **downgrades openspec to 2.0.0** — a breaking
  change conflicting with the AGENTS.md §3 pin of OpenSpec **2.3.0**.
  **Decision: do not run `--force`.** Recorded with justification (same
  disposition as add-product-ordering); recommend the factory track an openspec
  release that resolves the `tar` advisories, or accept the dev-tool risk.

---

## 7. Defects

| Id | Severity | Scenario / area | Repro command | Expected | Observed | Suspected file | Owner |
|---|---|---|---|---|---|---|---|
| test-1 | **major** | Contract conformance — null-emission on optional attributes (scenarios 7, 18 response shape; gate: task 9.1) | `uv run --with schemathesis pytest tests/contract/test_party_account_contract.py -q -k "conforms"` | Responses match the contract: optional attributes the contract declares non-nullable `string` (`PartyInteraction.orderId`, `SyncRun.reason`, `Customer.description`, `PartyRole.role/status`, `Account.accountType/state`) are **omitted** when absent (platform convention: product-ordering `if value is not None`, py-common `to_tmf_dict` `exclude_none` "no nulls") | The resource mappers emit `null` (e.g. every successful sync run returns `"reason": null`; every interaction without an order returns `"orderId": null`) → Schemathesis **ST108** "null is not of type string" on 2 operations | `services/party-account/src/party_account/events.py` (`customer_to_resource`, `party_role_to_resource`, `account_to_resource`), `interactions.py` (`_interaction_resource`), `sync_runs.py` (`_sync_run_resource`) | backend-developer |
| test-2 | minor | Contract conformance — empty filter values accepted (gate: task 9.1) | same as test-1, `-k "conforms"` | A filter value violating the contract `minLength: 1` (`?name=`, `?orderId=`) is rejected TMF 400 | The handler accepts the empty value and returns 200 (empty list) → Schemathesis **ST201** "schema-violating request accepted" on 2 operations | `services/party-account/src/party_account/reads.py` (`parse_*`/filter handling), `interactions.py` (`list_party_interactions`) | backend-developer |
| test-3 | minor | TM-PA-01/ICA-09 — admin/M2M collection filter wrongly 403 | `uv run pytest tests/security/test_party_account_security.py -q -k admin_collection_filter` (xfail) | An admin (and the M2M client) may filter a collection by any customer's `externalId`/`customerExternalId` → 200; the unassigned-filter 403 applies to **PMs only** (delivered ICA-09 pattern, identity-access `demo.py:196-209` guards the check inside `if _row_filter_applies():`) | `reads.py` calls `_reject_unassigned_filter(external_id, assigned or [])` **unconditionally**; for admin/M2M (`assigned=None` → `[]`) **any** filter → 403 | `services/party-account/src/party_account/reads.py` (`_reject_unassigned_filter` call sites: `list_customers`, `list_party_roles`, `list_accounts`) | backend-developer |
| test-4 | minor | build-3 — upsert race conversion does not work on real DSQL | (code review; not locally reproducible — needs real DSQL) | The design §2 `UniqueViolation`→UPDATE conversion succeeds in production | Real DSQL/Postgres aborts the transaction on 23505, so the same-transaction UPDATE raises `InFailedSqlTransaction`; the OCC-retry covers 40001/OC000, not 23505 | `services/party-account/src/party_account/repository.py` (`_upsert`) | backend-developer |

**Open question (not a defect — arbitration requested):** m-0331 build-2
cross-path idempotency (spec scenario vs principal-scoped keys). See §5.2.
Owner: **factory** (arbitrate spec-reword vs implementation-change).

---

## 8. Agent evals

N/A — this change ships **no agents/MCP tools** (proposal scope; the
party/account agent is roadmap change 12). The contract is kept strictly
TMF-conformant so it doubles as the future AgentCore Gateway tool surface (T-13
seam recorded).

---

## 9. Notes

- **Harness pattern.** `tests/contract/party_account_wsgi.py` follows the
  `product_ordering_wsgi.py` pattern: a WSGI adapter over the real
  `party_account.router.handler` with fakes for every `deps.py` seam (in-memory
  DSQL seeded with the demo projection + the PM→customer-a assignment, a
  scriptable policy client, a fake hub publisher, a mutable fake source client,
  a sentinel secrets fake) and a moto-backed idempotency table. The caller
  injection is scoped per module (`caller_injection`) per the m-0200 lesson.
- **Real-Cedar verification (m-0015 lesson).** The security suite verifies the
  deployed Cedar policy set two ways: (1) a faithful `DeployedCedarSemantics`
  fake that pins the **named-Client permit** (unlike the service's permissive
  unit fake, which lets any Client through) — runs everywhere; (2) the **real
  Cedar engine** (`cedarpy`, the Rust reference implementation) evaluating the
  deployed policy text — runs with `uv run --with cedarpy` (skips otherwise). A
  drift guard (`test_cedar_policy_text_matches_the_stack`) fails if the stack's
  policy statements change without the mirror being updated.
- **Defect pinning.** Defect test-3 and the m-0331 build-2 cross-path question
  are pinned as `xfail(strict=True)` — they document the expected behavior and
  will flip to XPASS (→ failure) when fixed, prompting removal of the xfail.
  They are **not** silently quarantined (galaxy-testing rule).
- **Integration suite.** `tests/integration/test_party_account_dev.py` covers
  all 9 task-9.3 legs against the deployed stack; it is `@pytest.mark.cloud`
  (skip-by-default, `GALAXY_RUN_CLOUD_TESTS=1` to run) and reads secrets from
  Secrets Manager at run time. The event leg registers the listener with
  `component=party-account` (the reliable source-prefix filter — never
  `eventType`, per the m-0082 caveat) and uses a rule-activation probe.
- **Branch movement.** While this stage ran, the factory/technical-designer
  committed design fixes (b03310f: SyncRunTrigger contract closed, CfnPolicy
  count reconciled to six, Flow 1 diagram aligned — m-0324/m-0325/m-0320) and
  board messages (790d560). None touched production code; the suites were
  re-run against the current HEAD (5c2f8f6) and the results above reflect it.