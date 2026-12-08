# Test report: add-project-management-core

Verdict: **PASS** (handoff status: PASS) — regression after the fix batch. **PM-DEFECT-1
(resolved)** and all 6 minors (RC-1/2/3, S-1/2/3, resolved) verified fixed with **no
regression**: contract 59/59 (the ST108 failures on the 4 list ops are gone), unit 239/239,
security 23/23, coverage 91% (>= 80%). The 3 disclosed backend-developer edits to test
files are verified **sound** — they pin the fixes, no assertion weakened, no leg skipped
(see "Regression re-test" below). The real-AWS integration leg (task 8.3) is
**post-deploy** and was not run (noted for the factory below).

Run (regression): 2026-12-08 · git `378b80d` (branch `change/add-project-management-core`)
Run (initial test stage): 2026-12-08T09:54:58Z · git `184e54b`

Scope: the **pre-deploy** test-hardening group (tasks 8.1, 8.2, 8.4) per the fast-track
risk-based decision. Task 8.3 (real-AWS integration) runs **after** the deploy (task 9.1)
and is deliberately **not** ticked here.

---

## Traceability

All 24 `#### Scenario:` in `specs/project-management/spec.md` (7 requirements). Unit tests
live in `services/project-management/tests/`; contract tests in
`tests/contract/test_project_management_contract.py`; security tests in
`tests/security/test_project_management_security.py`.

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 1 | Customer projects are created and fed from accepted orders | Accepted order creates project with sites and milestone | `test_projection.py::test_accepted_order_creates_project_with_sites_and_milestone` | PASS |
| 2 | " | Second order joins the existing project and site | `test_projection.py::test_second_order_joins_the_existing_project_and_site` | PASS |
| 3 | " | Redelivered event does not duplicate project data | `test_projection.py::test_redelivered_event_does_not_duplicate_project_data`; `test_consumer.py::test_duplicate_event_is_acked_without_reapplying`; `test_project_management_security.py::test_g_duplicate_event_redelivery_effect_free` | PASS |
| 4 | " | Downstream unavailability does not affect order acceptance | `test_projection.py::test_downstream_unavailability_raises_transient`; `test_consumer.py::test_transient_failure_reports_batch_item_failure_and_releases_claim` | PASS |
| 5 | Customer project API follows TMF630 conventions | Collection retrieval carries paging headers | `test_reads.py::test_collection_retrieval_carries_paging_headers`; contract `test_collection_retrieval_carries_paging_headers` | PASS |
| 6 | " | Duplicate command submission is idempotent | `test_writes.py::test_duplicate_command_submission_is_idempotent`; contract `test_duplicate_command_submission_is_idempotent` | PASS |
| 7 | " | Non-patchable field is rejected | `test_writes.py::test_non_patchable_field_is_rejected`; contract `test_non_patchable_field_is_rejected_naming_it`; security `test_c_mass_assignment_non_patchable_key_400_naming_it` | PASS |
| 8 | " | Missing project returns 404 | `test_reads.py::test_missing_project_returns_404`; contract `test_missing_project_returns_404_naming_the_id` | PASS |
| 9 | " | Unauthenticated request is refused | `test_reads.py::test_unauthenticated_request_is_refused_tmf_shape`; `test_router.py::test_unauthenticated_request_is_refused_tmf_shape_no_data`; contract `test_unauthenticated_request_is_rejected_with_tmf_401` (all 16 ops) | PASS |
| 10 | RAID and tasks are manageable | Risk is raised and closed | `test_writes.py::test_risk_is_raised_and_closed`; contract `test_risk_is_raised_and_closed_with_timestamped_transitions` | PASS |
| 11 | " | Task is assigned and completed | `test_writes.py::test_task_is_assigned_and_completed` | PASS |
| 12 | " | Duplicate creation is idempotent | `test_writes.py::test_ra_item_duplicate_creation_is_idempotent`; contract `test_duplicate_ra_item_key_returns_the_original_result` | PASS |
| 13 | Customer projects aggregate orders per site | Project shows per-site status | `test_reads.py::test_project_site_shows_services_and_rollup` | PASS |
| 14 | " | A new order joins the project | `test_projection.py::test_a_new_order_joins_the_project_with_its_items` | PASS |
| 15 | " | Cancellation is reflected in the roll-up | `test_projection.py::test_cancellation_is_reflected_in_the_rollup` | PASS |
| 16 | Milestones carry dates and roll up jeopardy | Jeopardy propagates to the milestone | `test_projection.py::test_jeopardy_propagates_to_the_milestone` (reason names only `oi-9` — T6) | PASS |
| 17 | " | Jeopardy clears on recovery | `test_projection.py::test_jeopardy_clears_on_recovery` | PASS |
| 18 | " | Milestone is achieved when all items complete | `test_projection.py::test_milestone_is_achieved_when_all_items_complete` | PASS |
| 19 | Project data is scoped to assigned customers | Unassigned customer is refused | `test_reads.py::test_unassigned_customer_is_refused_no_data`; security `test_a_unassigned_pm_refused_on_all_sixteen_operations` (403, no data, all 16 ops) | PASS |
| 20 | " | Assigned customer is allowed | `test_reads.py::test_assigned_customer_is_allowed`; security `test_a_assigned_pm_reads_collection_and_item` | PASS |
| 21 | " | Policy decision unavailable fails closed | `test_reads.py::test_policy_unavailable_fails_closed_503`; security `test_b_vp_unavailable_fails_closed_503_no_access` | PASS |
| 22 | Project state changes are announced as events | Milestone jeopardy event reaches the portal | event leg: `test_projection.py::test_jeopardy_propagates_to_the_milestone` (exactly one `MilestoneStateChangeEvent`); `test_events.py::test_milestone_state_change_envelope_carries_orderid`. The "connected portal view updates without a reload" leg is **out of scope** (the Portal is roadmap #20-23). | PASS (event leg) |
| 23 | " | Project creation publishes exactly one create event | `test_events.py::test_customer_project_create_envelope` (subject = project id, `orderid` = `po-1`); `test_projection.py::test_accepted_order_creates_project_with_sites_and_milestone` | PASS |
| 24 | " | Rejected change publishes nothing | `test_writes.py::test_non_patchable_field_is_rejected` (`publisher.published == []`); `test_writes.py::test_create_for_unassigned_customer_is_refused_no_row` | PASS |

**Result: 24/24 scenarios have >= 1 passing test.**

---

## Suites

Regression run (git `378b80d`, after the fix batch):

| Suite | Command | Passed | Failed | Skipped | Notes |
|---|---|---|---|---|---|
| Unit (project-management) | `uv run pytest services/project-management/tests` | **239** | 0 | 0 | +6 from the fix batch (RC/S pins); no regression |
| Security | `uv run --with cedarpy pytest tests/security/test_project_management_security.py` | **23** | 0 | 0 | incl. real-Cedar (cedarpy) verification |
| Contract (Schemathesis + explicit) | `uv run --with schemathesis pytest tests/contract/test_project_management_contract.py` | **59** | 0 | 0 | **ST108 resolved** — PM-DEFECT-1 fixed |

Initial run (git `184e54b`, for the record): unit 233/0, security 23/0, contract 54 passed /
**5 failed** — the 5 were the single root cause PM-DEFECT-1 (4 Schemathesis `ST108` on
`GET /projectSite`, `/milestone`, `/raItem`, `/projectTask` + 1 explicit
fix-direction-agnostic reproduction). All 5 are now green.

---

## Coverage

`uv run pytest services/project-management/tests --cov=project_management` — **package 91%
lines** (threshold 80%). Per module (all >= 82%):

| Module | Lines % | Module | Lines % |
|---|---|---|---|
| `domain.py` | 97% | `reads.py` | 96% |
| `projection.py` | 94% | `events.py` | 93% |
| `consumer.py` | 90% | `repository.py` | 92% |
| `router.py` | 91% | `config.py` | 88% |
| `deps.py` | 88% | `party_client.py` | 86% |
| `writes.py` | 84% | `order_client.py` | 82% |
| `m2m.py` | 100% | **TOTAL** | **91%** |

Gaps filled this stage (the build left these uncovered):
- `order_client.py` was at **0%** (the real product-order read client — only the fake was
  exercised). Added `test_order_client.py` (22 tests): URL construction, UUID boundary
  validation, the 404-permanent vs 503-transient error mapping (the T5 read-back retry
  classification), malformed-body and transport-error paths -> **82%**.
- `reads.py` was at **79%**. Added get-by-id tests for milestone/raItem/projectTask (3 of
  the 16 ops) + the invalid-filter/paging validation error paths -> **96%**.

---

## Defects

| Id | Severity | Status | Scenario / gate | Repro command | Expected | Observed | Suspected file | Owner |
|---|---|---|---|---|---|---|---|---|
| PM-DEFECT-1 | **major** | **FIXED** (commit `7d76234`; regression-verified — contract 59/59, ST108 gone) | Contract conformance (TMF630 `fields=`); blocks the Schemathesis gate (DoD 8.7) | `uv run --with schemathesis pytest tests/contract/test_project_management_contract.py -q` (or `curl '.../projectSite?fields=id'`) | A `fields=` selection returns a response conforming to the resource schema (the contract's `required` attributes survive — the product-ordering convention: "identity + required fields always survive the projection") | `fields=id` returns only `{id, href, @type}`, stripping the schema's `required` attributes (e.g. `ProjectSite` loses `customerProjectId, siteCode, siteName, rolledUpStatus`) -> Schemathesis `ST108` on 4 list ops; the contract is unsatisfiable as written | `services/project-management/src/project_management/reads.py` (`_IDENTITY_FIELDS = ("id","href","@type")` / `apply_fields`) **and/or** the `required` lists in `contracts/openapi/project-management.yaml` | backend-developer |

**PM-DEFECT-1 detail.** The contract declares `fields=` as an enum of every attribute **and**
a `required` list on each resource schema; the two are mutually inconsistent given the
handler's projection. The platform precedent is decisive: `product-ordering` keeps the
required fields alive under `fields=` (`orders.py::_IDENTITY_FIELDS` includes `state`, the
only required non-identity field), with the explicit comment "Identity + required fields
always survive the projection"; `party-account` instead relaxes `required` to identity-only.
`project-management` picked neither consistently — a handler that strips required fields with
a contract that requires them. **Fix (owner's choice, either aligns the two):** (a) make the
always-survive set per-resource = each resource's contract `required` set (product-ordering
convention — recommended; keeps the contract's stronger guarantee), or (b) relax the contract
`required` lists to identity-only (party-account convention). The reproduction test
`test_fields_selection_preserves_required_attributes` reads the `required` lists from the
contract, so it goes green under **either** fix. Not papered over: no product code was
changed; the defect is reported precisely.

**No other open defects.** The 6 minors from the review (RC-1/2/3, S-1/2/3) are fixed
(commits `43a7226`, `cac2647`, `61c08a2`, `3d717ab`) and pinned by the fix-batch unit tests
(+6) and the updated security T9; the full unit + security suites are green with no
regression.

---

## Dependency audits (AGENTS.md 8.6)

**pip-audit** (`uv run --with pip-audit pip-audit`): **clean** — "No known vulnerabilities
found" for all third-party packages. The only skips are the local `galaxy-*` workspace
packages (not published to PyPI — expected).

**npm audit**: 22 findings (1 low, 18 moderate, 3 high) across **three chains**, all in
**dev/build tooling**, none deployed as a runtime service, and **every available fix is
semver-major (breaking)** — so each is **justified**, not fixed (a breaking toolchain change
is out of the test stage's write scope and would violate the pinned versions):

| Chain | Severity | Reachability | Why justified |
|---|---|---|---|
| `@fission-ai/openspec@2.3.0 -> skills@1.9.0 -> tar@7.5.24` | high | **devDependency** (the OpenSpec CLI — spec tooling; not bundled in any deployable: the deployables are Python Lambdas + CDK + React apps) | `skills@1.9.0` pins `tar ^7.5.22`; **7.5.24 is the latest 7.x** (no patched 7.x exists); `tar` 8.x is outside `skills`' range. The only automated fix is `npm audit fix --force` -> **downgrade** openspec to 2.0.0, a breaking change against the OpenSpec **2.3.0** pin (AGENTS.md 3). |
| `jest` toolchain (`jest`, `@jest/*`, `babel-*`, `glob`, `test-exclude`) | moderate | **devDependency** (the test runner; not deployed) | The only fix is `jest@30.x`, a **semver-major** upgrade that would break the current jest config. |
| `aws-cdk-lib -> minimatch` | low | `aws-cdk-lib` is a **build/deploy tool** (infra synthesis), not a runtime service dependency; the finding is a minimatch DoS/cache-key issue (no RCE/data exposure) | The only fix is a **semver-major** `aws-cdk-lib` upgrade, which would churn the deployed infra. |

These are **pre-existing** repo-wide toolchain dependencies (not introduced by
add-project-management-core). **Routing note for the factory / devops-engineer:** track
upstream fixes — a `skills` release supporting a patched `tar` (or an openspec release that
drops/updates `skills`), a jest-30 migration, and a CDK upgrade — and revisit when a
non-breaking fix exists. None is a runtime exposure for the deployed system.

---

## Observations (non-blocking, for the post-build security review / devops)

- **`registerHub` action principal-type mismatch (latent).** The identity stack declares the
  `registerHub` action with `appliesTo.principalTypes: ['User']`
  (`infra/lib/identity-stack.ts`), but the project-management stack's
  `ProjectManagementRegisterHub` policy grants it to `Client::<m2mClientId>`
  (`infra/lib/project-management-stack.ts`). VP validation is **OFF** (reference-only), so
  this is not enforced and the deploy-time hub registration is not blocked at runtime (the
  policy matches the explicit Client principal). But the action schema does not reflect the
  policy — it would surface if validation were ever enabled. Worth a look during the deferred
  full STRIDE review / by devops. (Out of the T1-T12 threat-sketch scope, which covers
  `publishEvent`/T8, not `registerHub`.)

---

## Agent evals

**N/A** — add-project-management-core ships **no agents** (the project-status agent is
roadmap #13; the MCP/Gateway tool surface is a later change). No ADK eval sets to run.

---

## Real-AWS leg (post-deploy — NOT run, NOT ticked)

Task **8.3** (`tests/integration/test_project_management_dev.py` — the real-AWS integration
suite: CPQ order -> project appears; second order joins; redelivery effect-free; per-site
roll-up; cancellation; jeopardy seeding via the forward seam; scoping legs; the event leg)
**runs after the deploy (task 9.1)** — it needs the deployed stack and real IAM (moto cannot
catch IAM gaps). It is deliberately **not** run and **not** ticked in this pre-deploy stage.
**Factory: dispatch task 8.3 after task 9.1/9.2 (deploy + smoke).**

---

## Regression re-test (fix batch: PM-DEFECT-1 + 6 minors)

**Disclosed test-file edits — verified sound.** The backend-developer made surgical edits
to 3 test files per the "adjust tests pinning the fixes" mandate; each was reviewed
against the fix commits (`7d76234`, `43a7226`, `cac2647`, `61c08a2`, `3d717ab`):

1. `tests/contract/test_project_management_contract.py::test_fields_selection_and_unknown_attribute`
   — the old assertion `customerExternalId not in item` pinned the **defective** behaviour
   (PM-DEFECT-1 stripped required attrs). The new assertion
   `{"customerExternalId", "state", "source"} <= set(item)` pins the **fix** (required attrs
   survive the projection). Exclusion of non-selected optional attrs is still pinned — by
   the exact set-equality in `test_reads.py::test_fields_selection_and_unknown_attribute`
   (unit) — and the fix-direction-agnostic reproduction
   `test_fields_selection_preserves_required_attributes` (reads `required` from the
   contract, all list ops) is untouched. **Not a weakening.**
2. `tests/security/test_project_management_security.py::test_g_duplicate_event_redelivery_effect_free`
   (T9) — the effect-free assertions are all kept (second delivery acked, no second
   project, no second order link). Only the order read-back count moved 1 -> 2, the direct
   and disclosed consequence of the RC-2 fix (the dedupe claim now follows the commit, so
   a redelivered copy reprocesses idempotently before being acked as a duplicate — see
   `consumer.py` "claim AFTER the commit"). The scenario's oracle (no double effect) is
   unchanged. **Not a weakening.**
3. `tests/contract/project_management_wsgi.py` — adds `EVENT_DEDUPE_TABLE_NAME` to the
   harness env; required because `consumer.py` now fails fast at import when the dedupe
   table is unset (S-3 fix). Pure harness plumbing; no assertion touched. **Sound.**

**Results:** contract 59/59 (ST108 on the 4 list ops resolved), unit 239/239, security
23/23 (incl. real-Cedar), coverage 91% lines on `project_management` (every module >= 82%),
`npx openspec validate add-project-management-core --strict` valid. No leg skipped, no
flake observed (no re-run needed).

## Verdict rationale

- Every one of the 24 spec-delta scenarios has >= 1 passing test (unchanged by the fix batch).
- All suites green: unit 239, security 23 (incl. real-Cedar), contract 59 (Schemathesis).
- Coverage 91% (>= 80%) on `project_management`, error paths covered.
- Dependency audits run (initial stage); every npm finding justified (dev/build tooling, no
  non-breaking fix); pip-audit clean. The fix batch touched no dependency.
- PM-DEFECT-1 (major) is fixed and regression-verified; no open blocker/major defect.

Per the verdict rules (PASS requires all suites green, coverage >= 80% and no open
blocker/major defect), the test verdict is **PASS**. Remaining: the post-deploy real-AWS
leg (task 8.3) after deploy (task 9.1/9.2).
