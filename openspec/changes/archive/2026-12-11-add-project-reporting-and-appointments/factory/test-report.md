# Test report: add-project-reporting-and-appointments

**Verdict: PASS** — PM-DEFECT-4 fixed (1e3bbbd), redeployed and verified; the full task-8.3 real-AWS suite is green **29/29**. The two cycle-1 addenda below (BLOCKED/FAIL) are historical; the authoritative final record is “Task 8.3 cycle-2 re-test” at the end.
**Run:** 2026-12-11T08:27:23Z · branch `change/add-project-reporting-and-appointments`
**Stage:** test (task 8.3 real-AWS integration — cycle-2 re-test after the PM-DEFECT-4 fix + redeploy)
**Agent:** test-engineer

This change extends the delivered `services/project-management` component with the TMF646
`appointment` resource, the project jeopardy roll-up and the exportable `statusReport` resource
(nine new operations), plus an async SQS command entry. Tests are written against the **spec**
(the oracle), not the code. Task 8.3 (real-AWS integration) is deliberately **not** run here — it
belongs to the deploy stage (after 9.1/9.2).

---

## Traceability

Every `#### Scenario:` in the change's spec delta
(`openspec/changes/add-project-reporting-and-appointments/specs/project-management/spec.md`) —
the **21 new/changed scenarios** plus the **3 restated scoping scenarios** (delivered by #6,
mapped to their existing regression tests) — maps to at least one passing automated test.

Test-level key: **C** = contract (`tests/contract/test_project_management_contract.py`),
**S** = security (`tests/security/`), **U** = service unit
(`services/project-management/tests/`).

### Requirement: Appointments are bookable against projects and sites

| Scenario | Test(s) | Result |
|---|---|---|
| Appointment is booked against a project site | C::`test_appointment_is_booked_against_a_project_site`; S::`test_a_assigned_pm_allowed_the_nine_new_operations`; U::`test_appointment_commands.py::test_appointment_is_booked_against_a_project_site` | ✅ PASS |
| Invalid time window is rejected | C::`test_invalid_time_window_is_rejected`; U::`test_appointments.py::test_window_end_at_or_before_start_rejected`, `test_validate_create_checks_window`; U::`test_appointment_commands.py::test_invalid_time_window_is_rejected` | ✅ PASS |
| Duplicate booking is idempotent | C::`test_duplicate_booking_is_idempotent`; U::`test_appointment_commands.py::test_duplicate_booking_is_idempotent`; S::`test_f_duplicate_command_effect_free` (async leg) | ✅ PASS |
| Appointments are listed per project and site with paging | C::`test_appointments_are_listed_per_project_and_site_with_paging`; U::`test_reads.py::test_appointments_are_listed_per_project_and_site_with_paging` | ✅ PASS |

### Requirement: Appointment lifecycle follows TMF646

| Scenario | Test(s) | Result |
|---|---|---|
| Appointment is rescheduled before confirmation | C::`test_appointment_is_rescheduled_before_confirmation`; U::`test_appointments.py::test_patch_reschedule_while_initialized_allowed`; U::`test_appointment_commands.py::test_appointment_is_rescheduled_before_confirmation` | ✅ PASS |
| Rescheduling after confirmation is refused | C::`test_rescheduling_after_confirmation_is_refused`; U::`test_appointments.py::test_patch_reschedule_after_confirmation_refused`; U::`test_appointment_commands.py::test_rescheduling_after_confirmation_is_refused` | ✅ PASS |
| Appointment is confirmed and completed | C::`test_appointment_is_confirmed_and_completed`; U::`test_appointment_commands.py::test_appointment_is_confirmed_and_completed` | ✅ PASS |
| Appointment is cancelled before completion | C::`test_appointment_is_cancelled_before_completion`; U::`test_appointment_commands.py::test_appointment_is_cancelled_before_completion` | ✅ PASS |
| Disallowed lifecycle transition is rejected | C::`test_disallowed_lifecycle_transition_is_rejected`; U::`test_appointments.py::test_rejected_transitions_raise_409`; U::`test_appointment_commands.py::test_disallowed_lifecycle_transition_is_rejected` | ✅ PASS |

### Requirement: Appointment lifecycle changes are announced as events

| Scenario | Test(s) | Result |
|---|---|---|
| Booking publishes exactly one create event | C::`test_booking_publishes_exactly_one_create_event`; U::`test_events.py::test_appointment_create_envelope`; U::`test_appointment_commands.py::test_appointment_is_booked_against_a_project_site` (asserts the one create event) | ✅ PASS |
| Confirmation publishes a state-change event | C::`test_confirmation_publishes_state_change_event`; U::`test_events.py::test_appointment_state_change_envelope` | ✅ PASS |
| Rejected change publishes nothing | C::`test_rejected_change_publishes_nothing`; U::`test_events.py::test_appointment_outbox_rows_are_same_transaction`; U::`test_appointment_commands.py::test_rescheduling_after_confirmation_is_refused` (no event on the 409) | ✅ PASS |

### Requirement: Project jeopardy roll-up is reported

| Scenario | Test(s) | Result |
|---|---|---|
| Roll-up lists milestones in jeopardy with reasons | C::`test_jeopardy_summary_lists_milestones_in_jeopardy_with_reasons`; U::`test_reports.py::test_rollup_lists_jeopardy_milestone_with_reason_under_its_site`; U::`test_reads.py::test_jeopardy_summary_lists_milestones_in_jeopardy_with_reasons` | ✅ PASS |
| Roll-up clears on recovery | C::`test_jeopardy_summary_clears_on_recovery`; U::`test_reports.py::test_rollup_clears_when_milestone_jeopardy_clears` | ✅ PASS |
| Roll-up is empty when nothing is at risk | C::`test_jeopardy_summary_empty_when_nothing_at_risk`; U::`test_reports.py::test_rollup_empty_when_nothing_at_risk` | ✅ PASS |

### Requirement: Status reports are generated from live data (MODIFIED)

| Scenario | Test(s) | Result |
|---|---|---|
| Report reflects current state | C::`test_report_reflects_current_state`; U::`test_reports.py::test_report_reflects_current_state`; U::`test_report_commands.py::test_report_reflects_current_state` | ✅ PASS |
| Report includes jeopardy roll-up and upcoming appointments | C::`test_report_includes_jeopardy_rollup_and_upcoming_appointments`; U::`test_reports.py::test_report_includes_jeopardy_rollup_and_upcoming_appointments` | ✅ PASS |
| Report generation is recorded and retrievable | C::`test_report_generation_is_recorded_and_retrievable`; U::`test_reports.py::test_report_generation_is_recorded_and_retrievable`; U::`test_reads.py::test_status_report_list_is_newest_first_and_get_by_id` | ✅ PASS |
| Report export is a document download | C::`test_report_export_is_a_document_download`; U::`test_report_commands.py::test_report_export_is_a_document_download`; U::`test_pdf.py::test_render_smoke_produces_pdf_bytes` | ✅ PASS |
| Report for an unassigned customer is refused | S::`test_project_reporting_security.py::test_a_unassigned_pm_refused_403_no_data_all_nine_operations`; C::`test_policy_deny_new_operations_403_no_data`; U::`test_reads.py::test_status_report_of_unassigned_customer_is_refused` | ✅ PASS |

### Requirement: Project data is scoped to assigned customers (MODIFIED — 3 restated + 1 new)

| Scenario | Test(s) | Result |
|---|---|---|
| Unassigned customer is refused *(restated, #6)* | S::`test_project_management_security.py::test_a_unassigned_pm_refused_on_all_sixteen_operations`; U::`test_reads.py::test_unassigned_customer_is_refused_no_data` | ✅ PASS |
| Assigned customer is allowed *(restated, #6)* | S::`test_project_management_security.py::test_a_assigned_pm_reads_collection_and_item`; U::`test_reads.py` (assigned-customer reads) | ✅ PASS |
| Policy decision unavailable fails closed *(restated, #6)* | S::`test_project_management_security.py::test_b_vp_unavailable_fails_closed_503_no_access`; C::`test_policy_unavailable_fails_closed_503`; U::`test_router.py::test_policy_unavailable_is_503_fail_closed` | ✅ PASS |
| Appointment of an unassigned customer is refused *(new)* | S::`test_project_reporting_security.py::test_a_unassigned_pm_refused_403_no_data_all_nine_operations`; C::`test_pm_appointment_collection_row_filtered_and_unassigned_filter_403`; U::`test_reads.py::test_appointment_of_unassigned_customer_is_refused`, `test_router.py::test_unassigned_customer_item_is_403_no_data` | ✅ PASS |

**Coverage of the matrix: 24 / 24 scenarios (21 new/changed + 3 restated) — every scenario has at
least one passing test.**

---

## Suites

| Suite | Command | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|---|
| Service unit (project_management) | `uv run pytest services/project-management/tests -q` | 424 | 0 | 0 | ~28 s |
| Contract (project_management) | `uv run --with schemathesis pytest tests/contract -q -k project_management` | 113 | 0 | 2* | ~35 s |
| Security (project) | `uv run pytest tests/security -q -k project` | 50 | 0 | 1† | ~2 s |

\* The 2 contract skips are unrelated TMF-conformance tests needing `jsonschema` (cpq/inventory),
not project-management.
† The 1 security skip is the optional real-Cedar-engine (cedarpy) verification, which runs with
`uv run --with cedarpy pytest tests/security -k project`.

**Verify commands (tasks 8.1 / 8.2) — all pass:**
- 8.1: `uv run --with schemathesis pytest tests/contract -q -k project_management` → **113 passed, 2 skipped**
- 8.2: `uv run pytest tests/security -q -k project` → **50 passed, 1 skipped**

Schemathesis drives the real `project_management.router.handler` through the WSGI harness against
the extended `contracts/openapi/project-management.yaml` (25 operations): status-code conformance,
content type, TMF `Error` bodies, the resource schemas, the TMF630 paging/`fields=` conventions,
the required `Idempotency-Key` + gateway replay on the nine commands, and the closed
create/patch payloads. The explicit shape tests pin the deterministic error shapes, the
appointment lifecycle, the jeopardy roll-up, the report generate/export legs and the
presigned-URL shape/TTL.

---

## Coverage

Combined coverage on the changed package `project_management` (union of the service unit suite +
the contract suite + the security suite; data files combined with `coverage combine`):

| Package | Lines % | Notes |
|---|---|---|
| `project_management` (TOTAL) | **94%** | 2655 stmts, 163 miss — threshold 80% ✅ |
| `appointments.py` | 90% | TMF646 state machine + command handlers |
| `command_consumer.py` | 94% | async SQS entry |
| `commands.py` | 94% | envelope parsing + trust invariant |
| `config.py` | 84% | |
| `consumer.py` | 90% | order-feed consumer (#6) |
| `deps.py` | 86% | |
| `domain.py` | 97% | |
| `events.py` | 94% | outbox + event specs |
| `m2m.py` | 100% | |
| `models.py` | 100% | closed boundary models |
| `order_client.py` | 82% | |
| `party_client.py` | 86% | |
| `pdf.py` | 99% | fpdf2 renderer |
| `projection.py` | 94% | |
| `reads.py` | 98% | list/get handlers |
| `reports.py` | 94% | jeopardy roll-up + snapshot + generate/export |
| `repository.py` | 97% | parameterized SQL work functions |
| `router.py` | 97% | 25-route dispatch |
| `writes.py` | 88% | #6 write handlers |

Every module is ≥ 82%; the package total (94%) is well above the 80% threshold. Error paths
(400/401/403/404/409/500/503, permanent/transient classification, fail-closed policy) are
covered by the contract and security suites.

---

## Dependency audits (§8.6)

### pip-audit (uv workspace, incl. the new `fpdf2` pin) — CLEAN

`uv run --with pip-audit pip-audit` → **"No known vulnerabilities found."** The only skipped
entries are the internal `galaxy-*` workspace members (not published to PyPI — expected). The new
`fpdf2>=2.9.0,<3` pin (resolved to **fpdf2 2.9.0**) is a third-party package and **was audited —
no findings**.

### npm audit (npm workspaces) — 22 findings, all pre-existing dev/build tooling, justified

`npm audit` → **22 vulnerabilities (1 low, 18 moderate, 3 high)**. Every finding is:

1. **Pre-existing at the branch base** — verified against the merge-base lockfile
   (`b57377d`): every vulnerable package is already present there at the same version —
   `@fission-ai/openspec@2.3.0` → `skills@1.9.0` → `tar@7.5.24` (the 3 **high** findings,
   byte-identical to the base), plus `jest`/`@jest/*`/`babel-jest`/`babel-plugin-istanbul`/
   `test-exclude`, `glob@13` + its `minimatch` (7.0.0–11.0.9 range), and `aws-cdk-lib@2.278.0`.
   The test work (8.1/8.2/8.4) touches **no** dependency manifest; the branch's only dependency
   addition (task 1.2's `packages/api-clients` codegen devDeps — `openapi-fetch`, `eslint`,
   `openapi-typescript`, `typescript`) introduces **no** vulnerable package (the `minimatch@5.1.9`
   it pulls is outside the vulnerable 7.0.0–11.0.9 range). Root `dependencies` is `{}`.
2. **Confined to dev/build tooling — no runtime/deployed surface:**
   - `@fission-ai/openspec@2.3.0` (pinned devDependency, AGENTS.md §3) → `skills@1.9.0` →
     `tar@7.5.24` — the **3 high** findings. The OpenSpec CLI is a local spec tool, never deployed.
   - `jest@30.5.2` + `@jest/*` + `babel-jest` + `babel-plugin-istanbul` + `test-exclude` +
     `glob@13` (moderate) — under `infra/` (`@galaxy/infra` test tooling).
   - `aws-cdk-lib@2.278.0` (low) — under `infra/` (CDK build).
   - `minimatch` (moderate) — transitive of eslint / openapi-typescript (lint/codegen).
3. **No non-breaking fix exists** — `npm audit fix --dry-run` clears **nothing**; every remedy is
   `npm audit fix --force`, i.e. a **breaking downgrade** of the pinned OpenSpec CLI
   (2.3.0 → 2.0.0), which AGENTS.md §3 forbids.

**Disposition: justified (not fixed).** The runtime/deployed surface is clean — the Python
services are clean per pip-audit, and the UI packages (`packages/ui-kit`, `packages/api-clients`)
carry no findings. The pre-existing tooling findings are tracked for the infra owner (board
red-flag posted to `devops-engineer` + `factory`); they are outside this change's tests-only scope
and cannot be remediated without violating the OpenSpec pin.

---

## Defects

| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Owner |
|---|---|---|---|---|---|---|---|
| — | — | — | — | — | — | — | — |

**No production defects found.** Every spec scenario passes against the delivered implementation.

Two **test-infrastructure** gaps were found and fixed within the tests-only scope (not production
defects):

- **T-INFRA-1 (fixed):** the project-management contract and security modules relied on the
  process-wide `galaxy_common.handler.authenticate` injection installed at harness import. Under
  the combined verify commands (`pytest tests/contract -k project_management`,
  `pytest tests/security -k project`) the **last-imported** harness's injection won (the m-0200
  lesson), so the PM row-filter / `created_by` / Cedar legs ran under another component's principal
  and 3 pre-existing security tests + 2 contract tests failed. Fixed by adding the m-0200
  per-test `caller_injection()` fixture to both modules (commits `989c5f2`, `e7ba507`). This was
  pre-existing (reproduced on the base commit) and is a test-harness fix, not a code change.

---

## Agent evals

No agents or MCP tools in this change (the project-status agent is roadmap #13; design › §10
"Workflows, MCP/agents, UI — none"). **N/A** — no ADK eval sets to run.

---

## Notes for the next stage

- **Task 8.3 (real-AWS integration)** is intentionally deferred to the deploy stage (after 9.1/9.2)
  per the handoff — moto cannot catch IAM gaps; the devops heads-up (board m-0910) lists the
  deploy-time seams (live PM API, named-Client permit, Cedar bare-entityType lesson, hub listener
  registration).
- The contract can be re-exercised against the deployed endpoint after 9.1 (the command in the
  contract module docstring).
- The pre-existing npm-audit tooling findings are flagged to `devops-engineer` + `factory` for
  tracking (OpenSpec pin forbids the only available fix).
---

## Regression re-test after code-review fixes (RC-1..RC-4)

**Verdict: PASS** · Run: 2026-12-09T09:2xZ (UTC) · HEAD `c4df2fc` · branch `change/add-project-reporting-and-appointments`
**Agent:** test-engineer · scope: regression verification of the RC fixes (commits `2f79b7a` RC-1,
`d6c2ef0` RC-2, `522768c` RC-3, `0265be5` RC-4). Tests only — no production code touched.

### Suites re-run — all green

| Suite | Command | Passed | Failed | Skipped |
|---|---|---|---|---|
| py-common unit (RC-1/RC-2/RC-4 land here) | `uv run pytest packages/py-common/tests -q` | 172 | 0 | 0 |
| Service unit (project_management) | `uv run pytest services/project-management/tests -q` | 425 | 0 | 0 |
| Contract (project_management) | `uv run --with schemathesis pytest tests/contract -q -k project_management` | 113 | 0 | 2* |
| Security (project) | `uv run pytest tests/security -q -k project` | 50 | 0 | 1† |

\* † the same two skips as the original run (unrelated TMF-conformance tests needing `jsonschema`;
optional real-Cedar engine). Service-unit count moved 424 → 425: RC-1 added the cross-entry test,
RC-2 added the envelope-correlation substitution test, RC-3 deleted the two `jeopardy_rollup_by_site`
unit tests, RC-4's three tests landed in py-common (172 there).

### RC-1 cross-entry idempotency — regression proven

The two pinning tests exist and pass on HEAD:

- `packages/py-common/tests/test_idempotency.py::test_record_key_is_entry_independent_across_lambda_names`
- `services/project-management/tests/test_commands.py::test_cross_entry_duplicate_is_deduplicated`

Both set `AWS_LAMBDA_FUNCTION_NAME` differently for the router vs command-consumer entry and prove a
duplicate `Idempotency-Key` + principal across the two entries is deduplicated (core runs once; the
async leg returns `duplicate`, one row, one event). **Verified they fail without the fix:** on a
temporary worktree at the pre-fix commit `170553b` with only the test files taken from `2f79b7a`,
both fail with exactly the double-execution mode — `assert 2 == 1` (core re-executed) and
`assert 'processed' == 'duplicate'` (cross-entry duplicate re-processed). The worktree was removed
afterwards; the main tree is untouched.

### RC-2 / RC-3 / RC-4

- **RC-2:** substitution tests pass at both levels (py-common `test_observability.py`, PM
  `test_commands.py::test_malformed_envelope_correlation_id_is_substituted`); the malformed id
  appears nowhere in the outbox envelope. `observability.py` coverage 100%.
- **RC-3:** the deleted `jeopardy_rollup_by_site` had **no** traceability-matrix mapping (the
  contracted behaviour is covered by `test_reports.py::test_rollup_*` and the contract/security
  suites, all green); the injection-guard test now exercises the live `jeopardy_rollup_inputs`
  path and passes.
- **RC-4:** the three `peek_duplicate` seam tests pass in py-common; `idempotency.py` coverage 90%.

### Traceability — 24/24 still maps

Every scenario's mapped tests were re-checked against the tree: all exist and pass (the full suites
above are green). Two matrix citations were **inaccurate at the original run** (wrong file
attribution, pre-existing — not caused by the RC fixes) and are corrected in this report:

- "Rescheduling after confirmation is refused": cited `test_appointments.py::test_rescheduling_after_confirmation_is_refused` (never existed); the row's other two citations (`test_appointments.py::test_patch_reschedule_after_confirmation_refused`, `test_appointment_commands.py::test_rescheduling_after_confirmation_is_refused`) are the real tests — all pass.
- "Unassigned customer is refused (restated, #6)": cited `test_router.py::test_unassigned_customer_is_refused_no_data`; the test lives in `test_reads.py` — passes.

Scenario coverage is unchanged: **24 / 24 scenarios, every one with at least one passing test.**

### Coverage (changed packages)

| Package | Lines % | Notes |
|---|---|---|
| `project_management` | 92% (unit suite alone; 94% combined with contract+security in the original run) | threshold 80% ✅ |
| `galaxy_common.idempotency` | 90% | RC-1/RC-4 file |
| `galaxy_common.observability` | 100% | RC-2 file |

### Dependency audits — posture unchanged

- `uv run --with pip-audit pip-audit` → **"No known vulnerabilities found."** (only skips: internal
  `galaxy-*` workspace members, not on PyPI — expected).
- `npm audit` → **22 vulnerabilities (1 low, 18 moderate, 3 high)** — identical counts and packages
  to the original run; all pre-existing dev/build tooling (OpenSpec CLI pin, jest/glob under infra,
  aws-cdk-lib), no non-breaking fix exists (board red-flag m-0941 tracks them with devops/factory).

### Defects

None. The RC fixes introduced **no regressions**; the traceability matrix holds.

---

## Task 8.3 — real-AWS integration suite (deploy stage)

**Verdict: BLOCKED — production defect PM-DEFECT-4 (board m-0974)** · Run: 2026-12-11 (UTC) · branch `change/add-project-reporting-and-appointments`
**Agent:** test-engineer · scope: the real-AWS integration suite `tests/integration/test_project_management_dev.py` against the deployed dev stack (task 8.3). Tests only — no production code touched.

**Run command:**
`GALAXY_RUN_CLOUD_TESTS=1 AWS_PROFILE=aws-toolkit AWS_DEFAULT_REGION=us-east-2 .venv/bin/python -m pytest tests/integration/test_project_management_dev.py -q -rf -p no:cacheprovider`

**Result: 4 failed · 23 passed · 1 skipped · 1 error (29 tests = 14 #6 regression legs + 15 new #7 legs).**
- The **4 failures** are all one production defect — **PM-DEFECT-4** (below). They fail at `generate → HTTP 400`.
- The **1 skip** is the transient/DLQ leg (`async_transient_failure_redelivers_to_dlq`): it polls the DLQ up to `DLQ_POLL_TIMEOUT_S=420` then skips when the DLQ stays empty (the redelivery window did not close within the test budget).
- The **1 error** is a **transient** HTTP 503 from the *product-ordering* API during the #6 `customer_b_project` seed (`CatalogUnavailable — "Product catalog is unavailable; order not accepted"`). Infrastructure flakiness in a dependency at seed time — **not** a regression and **not** a PM defect (all 14 #6 legs passed on the prior run; the seed uses a fresh idempotency key, so a re-run recovers).

### The blocker — PM-DEFECT-4 (production defect; reported, NOT fixed here)

`POST /tmf-api/projectManagement/v5/statusReport` returns **400 InvalidInput** (empty message) for any project that has an **upcoming appointment**. Root cause: `select_upcoming_appointments` (`reports.py:233`) passes the raw DSQL `uuid.UUID` `site_id` into the `str`-typed `SnapshotUpcomingAppointment.siteId` — the **one** id field in the module not wrapped in `str()` (every sibling field in `reports.py` and every resource builder in `events.py` — incl. `appointment_to_resource:255` — wraps it). Pydantic v2 does not coerce UUID→str, so a `ValidationError` is raised inside `generate_status_report`'s transaction and leaks out through `map_exception` as a 400. Reproduced against the live dev DSQL via the production read path (`repository.report_projection_rows` + `build_snapshot`): `ValidationError ... siteId ... Input should be a valid string [input_type=UUID]`. Reported to backend-developer as board red-flag **m-0974** with a one-line suggested fix (`siteId=str(row["site_id"]) if row.get("site_id") else None`). **Task 8.3 is not ticked until this is fixed and redeployed and the suite re-run green.**

The 4 blocked legs: `report_reflects_current_state_and_is_retrievable`, `report_includes_jeopardy_rollup_and_upcoming_appointment`, `report_export_is_a_document_download`, `scoping_unassigned_pm_refused_403_no_data`.

### Test-side fix applied — Issue A (datetime format; a TEST bug, not production)

The snapshot `validFor`/`dueDate` assertions originally compared against literal `…Z` strings, but the service renders `+00:00` via `datetime.isoformat()`. Fixed **in the tests** (both sides parsed with the `_dt` helper) — no production change. Those legs now pass.

### Integration traceability — 21 spec-delta scenarios → real-AWS legs

Key: **I** = real-AWS integration leg (`tests/integration/test_project_management_dev.py`), the deployed-stack column added to the build-stage C/S/U matrix above (which stays green and accurate). ✅ = passes on dev · ⛔ = blocked by PM-DEFECT-4.

| # | Scenario | I:: leg | Result |
|---|---|---|---|
| 1 | Appointment is booked against a project site | `test_pm_dev_7__appointment_lifecycle_book_reschedule_confirm_refuse_complete` | ✅ |
| 2 | Invalid time window is rejected | `test_pm_dev_7__appointment_cancel_disallowed_and_invalid_window` | ✅ |
| 3 | Duplicate booking is idempotent | `test_pm_dev_7__duplicate_booking_is_idempotent` | ✅ |
| 4 | Appointments are listed per project and site with paging | `test_pm_dev_7__appointment_list_paging_and_site_filter` | ✅ |
| 5 | Appointment is rescheduled before confirmation | `test_pm_dev_7__appointment_lifecycle_book_reschedule_confirm_refuse_complete` | ✅ |
| 6 | Rescheduling after confirmation is refused | `test_pm_dev_7__appointment_lifecycle_book_reschedule_confirm_refuse_complete` | ✅ |
| 7 | Appointment is confirmed and completed | `test_pm_dev_7__appointment_lifecycle_book_reschedule_confirm_refuse_complete` | ✅ |
| 8 | Appointment is cancelled before completion | `test_pm_dev_7__appointment_cancel_disallowed_and_invalid_window` | ✅ |
| 9 | Disallowed lifecycle transition is rejected | `test_pm_dev_7__appointment_cancel_disallowed_and_invalid_window` | ✅ |
| 10 | Booking publishes exactly one create event | `test_pm_dev_7__event_leg_appointment_create_state_change_and_silence` | ✅ |
| 11 | Confirmation publishes a state-change event | `test_pm_dev_7__event_leg_appointment_create_state_change_and_silence` | ✅ |
| 12 | Rejected change publishes nothing | `test_pm_dev_7__event_leg_appointment_create_state_change_and_silence` | ✅ |
| 13 | Roll-up lists milestones in jeopardy with reasons | `test_pm_dev_7__jeopardy_summary_lists_clears_and_empty` | ✅ |
| 14 | Roll-up clears on recovery | `test_pm_dev_7__jeopardy_summary_lists_clears_and_empty` | ✅ |
| 15 | Roll-up is empty when nothing is at risk | `test_pm_dev_7__jeopardy_summary_lists_clears_and_empty` | ✅ |
| 16 | Report reflects current state | `test_pm_dev_7__report_reflects_current_state_and_is_retrievable` | ⛔ PM-DEFECT-4 |
| 17 | Report includes jeopardy roll-up and upcoming appointments | `test_pm_dev_7__report_includes_jeopardy_rollup_and_upcoming_appointment` | ⛔ PM-DEFECT-4 |
| 18 | Report generation is recorded and retrievable | `test_pm_dev_7__report_reflects_current_state_and_is_retrievable` | ⛔ PM-DEFECT-4 |
| 19 | Report export is a document download | `test_pm_dev_7__report_export_is_a_document_download` | ⛔ PM-DEFECT-4 |
| 20 | Report for an unassigned customer is refused | `test_pm_dev_7__scoping_unassigned_pm_refused_403_no_data` | ⛔ PM-DEFECT-4 |
| 21 | Appointment of an unassigned customer is refused | `test_pm_dev_7__scoping_unassigned_pm_refused_403_no_data` | ⛔ PM-DEFECT-4 |

**15 / 21 scenarios have a passing real-AWS leg; the 6 report/scoping scenarios (16–21) are blocked by PM-DEFECT-4.** Their build-stage C/S/U legs remain green — the defect is specific to the deployed snapshot-assembly path, so the scenarios are still covered at the unit/contract/security level.

Additional task-8.3 legs beyond the 21 scenarios (D6 async command entry + auth): `async_create_appointment_appears_via_api` ✅, `async_duplicate_idempotency_key_original_result` ✅, `async_stale_command_acked_permanent` ✅, `async_transient_failure_redelivers_to_dlq` ⏭ skip, `scoping_unauthenticated_refused_401` ✅.

### Coverage & dependency audits (unchanged; task 8.3 touches no manifest)

- `project_management` combined coverage **94%** (unit ∪ contract ∪ security) — ≥80% threshold ✅ (per-module table above).
- `pip-audit` → **"No known vulnerabilities found"** incl. the new `fpdf2>=2.9.0,<3` pin (resolved 2.9.0).
- `npm audit` → 22 pre-existing dev/build-tooling findings (1 low / 18 moderate / 3 high), all present at the branch base, no non-breaking fix (OpenSpec pin) — **justified, tracked as board m-0941**. The task-8.3 work changes no dependency manifest.

### Defects (task 8.3)

| Id | Severity | Scenario | Repro | Expected | Observed | Suspected file | Owner |
|---|---|---|---|---|---|---|---|
| **PM-DEFECT-4** (board m-0974) | major | Report generate / export / unassigned-scoping on a project with an upcoming appointment | `POST /statusReport` on a project with a non-terminal, window-not-ended appointment | `201` + snapshot | `400 InvalidInput` (empty) — leaked `ValidationError` (UUID→str) | `reports.py:233` `select_upcoming_appointments` | backend-developer |

**Next:** backend-developer fixes PM-DEFECT-4 (one-line `str()` wrap) + redeploys; test-engineer re-runs this suite and ticks 8.3 once green.

---

## Task 8.3 real-AWS integration (tests/integration/test_project_management_dev.py)

**Verdict: FAIL** — pending **PM-DEFECT-4** (major product defect, owner `backend-developer`; board m-0980).
**Run:** 2026-12-11T05:36:05Z · `bd19055` · branch `change/add-project-reporting-and-appointments`
**Agent:** test-engineer · scope: task 8.3 real-AWS integration suite against the deployed dev stack
(`GALAXY_RUN_CLOUD_TESTS=1`; secrets read from Secrets Manager at run time — TM-06, none hard-coded).

### Result: 25 / 29 legs PASS — the 4 report legs are blocked by PM-DEFECT-4

| Suite | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|
| `tests/integration/test_project_management_dev.py` (8.3 real-AWS, dev) | 25 | 4 | 0 | 345 s |

**Passing (25):** all 14 #6 base legs (event leg, accepted CPQ order → project+sites+milestone,
second-order join, redelivered event, per-site status, new-order items, jeopardy propagate/clear,
order-completed → milestone achieved, cancellation excluded from roll-up, TMF630 paging/fields/404/
patch, RAID+tasks, PM scoping, party-sim setup) and the #7 legs: appointment lifecycle
(book→reschedule→confirm→refused-reschedule→complete), cancel + disallowed transition + invalid
window, list paging/site filter, duplicate-booking idempotency, the D6 async command channel
(create appears via API, duplicate idempotencyKey → original, transient → redelivery → DLQ, stale →
acked-permanent), the appointment event leg (one create event + one state-change event + silence on
the refused reschedule) and the jeopardy roll-up (lists with reason / clears / empty).

**Failing (4) — all report generation, all blocked by PM-DEFECT-4:**
- `test_pm_dev_7__report_reflects_current_state_and_is_retrievable`
- `test_pm_dev_7__report_includes_jeopardy_rollup_and_upcoming_appointment`
- `test_pm_dev_7__report_export_is_a_document_download`
- `test_pm_dev_7__scoping_unassigned_pm_refused_403_no_data` (generates a report as admin before the
  403 assertions, so it fails at the generate step; the 403 scoping itself is untested here)

### PM-DEFECT-4 (major, owner backend-developer)

Report generation returns a bare `400 InvalidInput` for any project with an upcoming
(initialized/confirmed, window not yet ended) appointment.

- **Scenarios blocked:** “Report reflects current state”, “Report includes jeopardy roll-up and
  upcoming appointments”, “Report generation is recorded and retrievable”, “Report export is a
  document download” (+ the appointment/report 403 scoping leg, which generates a report first).
- **Repro:** `GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_project_management_dev.py -k report`
  against the deployed dev stack — or `POST /tmf-api/projectManagement/v5/statusReport` for any project
  with an upcoming appointment.
- **Expected:** `201` with the snapshot (project, sites, milestones, jeopardy roll-up, open RAID,
  upcoming appointments).
- **Observed:** bare `400 InvalidInput` with no field detail — the leaked `pydantic.ValidationError`
  is mapped by `galaxy_common.tmf.map_exception` to `TmfApiError(VALIDATION)` with no message.
- **Root cause (proven):** `services/project-management/src/project_management/reports.py:233` —
  `select_upcoming_appointments` builds `SnapshotUpcomingAppointment(siteId=row.get("site_id"), ...)`.
  DSQL/psycopg returns `project_appointment.site_id` (a `uuid` column) as a `UUID` object;
  `SnapshotUpcomingAppointment.siteId` is typed `str`, so pydantic raises
  `ValidationError('Input should be a valid string', input=UUID(...))`. Every sibling field wraps with
  `str()` (`id=str(row["id"])`); `siteId` is the one unwrapped reference.
- **Evidence:** (1) the suite's built-in report-failure diagnostic (added in `bd19055`) captured
  `VALIDATION loc=siteId msg='Input should be a valid string' type='string_type' input=UUID(...)`;
  (2) local repro — `select_upcoming_appointments` with a `UUID` `site_id` raises `ValidationError`,
  with `str(site_id)` it succeeds.
- **Why the unit tests missed it:** `services/project-management/tests/test_reports.py` uses string
  site ids (`SITE_A = "site-a"`), never a `UUID` object, so the type mismatch only appears against
  real DSQL rows.
- **Suggested fix (backend-developer; production code NOT touched by test-engineer):**
  `siteId=str(row["site_id"]) if row.get("site_id") is not None else None` — and add a unit test that
  passes a `UUID` object as `site_id` to pin the conversion.

### Traceability impact

The 4 report scenarios above are the only spec-delta scenarios without a passing **real-AWS** test.
They remain mapped to their passing contract/security/unit tests (the matrix above is unchanged), so
the traceability requirement (every scenario has ≥1 passing automated test) still holds at the
contract/unit level; the real-AWS leg is blocked by PM-DEFECT-4. **Task 8.3 is NOT ticked** pending
the fix.

### Re-test plan

After backend-developer fixes PM-DEFECT-4 and devops redeploys the PM Lambda: re-run the 4 report
legs plus the full 8.3 suite (regression). The report-failure diagnostic will surface any further
report-assembly type mismatches with the exact field.

### Environment notes

- EventBridge rule-activation used the #6 suite's activation-probe pattern; no rule-activation
  flakiness was observed in this run (the event leg passed).
- Teardown cleaned the seeded rows (the module teardown deletes the customer-a/b projection rows,
  appointments, reports and outbox rows).


---

## Task 8.3 cycle-2 re-test (final) — real-AWS suite GREEN 29/29

**Verdict: PASS** · Run: 2026-12-11T08:27:23Z · branch `change/add-project-reporting-and-appointments`
**Agent:** test-engineer · scope: task-8.3 real-AWS integration suite re-run after the PM-DEFECT-4 fix
(backend-developer `1e3bbbd`) was redeployed (devops, deploy-report §14, gate leg 4/4 PASS, board m-1038).
This section **supersedes the two cycle-1 addenda above** (which recorded the pre-fix BLOCKED/FAIL state).

**Run command:**
`GALAXY_RUN_CLOUD_TESTS=1 AWS_PROFILE=aws-toolkit AWS_REGION=us-east-2 uv run pytest tests/integration/test_project_management_dev.py -v -rs -p no:cacheprovider`

### Result: 29 / 29 legs PASS (355 s)

| Suite | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|
| `tests/integration/test_project_management_dev.py` (8.3 real-AWS, dev) | **29** | 0 | 0 | 355 s |

The **4 cycle-1 PM-DEFECT-4 report legs now pass**: `report_reflects_current_state_and_is_retrievable`,
`report_includes_jeopardy_rollup_and_upcoming_appointment`, `report_export_is_a_document_download`,
`scoping_unassigned_pm_refused_403_no_data`. All 14 #6 base legs and the remaining #7 legs (appointment
lifecycle/cancel/list/duplicate, the D6 async command channel, the appointment event leg, the jeopardy
roll-up, the 401/403 scoping legs) pass.

### PM-DEFECT-4 — verified fixed and closed

The fix (`reports.py select_upcoming_appointments` now coerces `siteId=str(row['site_id']) if row.get('site_id')
else None`, commit `1e3bbbd`, with pinning unit tests in `tests/test_reports.py`) is deployed and confirmed
end-to-end: `POST /statusReport` returns `201` with the snapshot including `upcomingAppointments` for a project
with an upcoming appointment (devops gate leg 4/4; the suite's report legs agree). Board red-flag **m-0980**
(raised by test-engineer) is **verified and closed** by the raiser. The duplicate m-0974 was closed in cycle 1.

### Test-side change in this cycle (tests only — no production code touched)

The export leg's **R5 log-hygiene scan** (`_assert_presigned_url_absent_from_logs`) hardcoded the log group as
`/aws/lambda/<fn>`, but the deployed PM functions use a **CDK-created log group** (`LoggingConfig.LogGroup`,
e.g. `Galaxy-dev-ProjectManagement-ProjectManagementApiFunctionLogGroup…`). The scan now resolves the group from
the function configuration and falls back to the default. With the fix the R5 scan runs against the correct group
and passes (the presigned-URL signature is absent from the router logs). This is a test-infrastructure correction,
not a production change.

### Note — transient→DLQ leg (timing-constrained end-to-end assertion)

`async_transient_failure_redelivers_to_dlq` passed in the final run. Its end-to-end dead-letter assertion is
timing-constrained by design: five receives at the queue's 300 s visibility timeout take ~20 min, beyond the
`DLQ_POLL_TIMEOUT_S=420` poll window, so the leg polls the DLQ for a bounded window and asserts the message is
still being redelivered otherwise. The **core D6/R12 behaviour is always asserted** and passing: the
`maxReceiveCount=5` redrive policy to the command DLQ, and the transient classification pinned by a direct
consumer invocation (`batchItemFailures` non-empty). The leg's outcome can therefore vary run-to-run (it skipped
in the two cycle-1 runs and passed here); this is a test-budget limitation, not a product defect, and the
redrive/classification guarantees hold regardless.

### Traceability — 21/21 spec-delta scenarios now have a passing real-AWS leg

The cycle-1 matrix above (scenarios 1–21) is now **fully green** on the deployed stack: scenarios 16–21
(report reflect / jeopardy+upcoming / recorded+retrievable / export / unassigned report / unassigned appointment)
were the PM-DEFECT-4 blockers and all pass. Combined with the build-stage contract/security/unit matrix (also
green), **every scenario in the change has at least one passing automated test.**

### Coverage & dependency audits — unchanged

Task 8.3 touches no dependency manifest. `project_management` combined coverage 94% (≥80% ✅); `pip-audit` clean
(incl. the `fpdf2` pin); `npm audit` 22 pre-existing dev/build-tooling findings, unchanged and tracked as board
m-0941.

### Defects (task 8.3) — none open

PM-DEFECT-4 is fixed, redeployed and verified (closed). No new defects. The only test-side change was the
export-leg log-group resolution fix above.

### Handoff

Task 8.3 is ticked. Next stage: **docs** (tech-writer, tasks 10.1–10.3 — review-request m-1040 posted), then
review-code / review-security / archive per the factory sequence.
