# Test report: add-project-reporting-and-appointments

**Verdict: PASS**
**Run:** 2026-12-09T07:58:19Z · `e7ba507` · branch `change/add-project-reporting-and-appointments`
**Stage:** test (build group 8 — tasks 8.1, 8.2, 8.4; task 8.3 real-AWS runs after deploy)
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
