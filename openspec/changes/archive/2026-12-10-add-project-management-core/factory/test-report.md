# Test report: add-project-management-core

**Current verdict: PASS (task 8.3 real-AWS leg + all suites green)** — the suite
`tests/integration/test_project_management_dev.py` ran against the deployed dev stack and **all 14
tests pass (24/24 spec-delta scenarios)**, after **PM-DEFECT-2** (the product-ordering audience
gap, fixed by devops `793b4d7`) and the test-harness fixes (ListFunctions pagination + a setup
purge of stale projection rows; plus a defensive psycopg `__version__` shim). A **corrupted dev
test venv** (METADATA stripped from ~50/74 packages — external to this change) was found and
**repaired** (`uv sync --all-packages --reinstall`); after the repair **unit 239 / contract 59 /
security 23 are all green** and the cloud suite was re-confirmed. The change is **test-complete**;
ready to archive.

Run (task 8.3 real-AWS, PASS): 2026-12-09 · git `c9078fa`+harness fixes (branch `change/add-project-management-core`) · dev stack, `GALAXY_RUN_CLOUD_TESTS=1` · **14 passed / 0 failed (156.72s)**; re-confirmed post-venv-repair
Run (task 8.3 real-AWS, first attempt): 2026-12-09 · git `4465936` · blocked by PM-DEFECT-2 (now fixed)
Run (regression): 2026-12-08 · git `378b80d` (branch `change/add-project-management-core`)
Run (initial test stage): 2026-12-08T09:54:58Z · git `184e54b`

Scope: the **pre-deploy** test-hardening group (tasks 8.1, 8.2, 8.4) per the fast-track
risk-based decision, **plus task 8.3** (real-AWS integration), which ran after the deploy
(task 9.1) and is now **ticked** — see "Real-AWS leg (task 8.3)" below.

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

**Result: 24/24 scenarios have >= 1 passing test** (pre-deploy suites: unit + contract +
security). The **real-AWS leg (task 8.3)** re-proves all 24 scenarios against the deployed
stack — **PASS, 14/14** (2026-12-09) after PM-DEFECT-2 (fixed) and three test-harness fixes.
See "Real-AWS leg (task 8.3)" below.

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
| PM-DEFECT-2 | **blocker** | **FIXED** (devops commit `793b4d7`; re-run 14/14 green — see "Real-AWS leg (task 8.3)") | All 13 functional legs of task 8.3 (every spec-delta scenario that needs the event-fed projection: 1–4, 13–18, 22–23) | `GALAXY_RUN_CLOUD_TESTS=1 AWS_PROFILE=aws-toolkit uv run pytest tests/integration/test_project_management_dev.py -q` (or the manual repro: PM M2M token → `GET {PO_API}/productOrder/<id>` → was 401 InvalidAudience, now 200) | The PM consumer's order read-back with its own M2M token passes the product-ordering API audience gate, the projection materializes, and the suite passes | (was) 401 `InvalidAudience` — the PM M2M client `68htmahb3d6dfbujf6g59b2792` was absent from the PO API's `GALAXY_AUTH_AUDIENCE`; every projection event failed transient → DLQ; no project ever appeared. **Fixed:** `projectManagementM2mClientId` prop added + audience extended + ProductOrdering redeployed | `infra/lib/product-ordering-stack.ts` (audience prop list — `projectManagementM2mClientId` added); design.md Migration Plan step 3's "folds into GALAXY_AUTH_AUDIENCE automatically" claim was wrong for the PO API | devops-engineer |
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

## Real-AWS leg (task 8.3) — RUN against dev 2026-12-09 · **PASS — 14/14 (24/24 scenarios)**

The suite `tests/integration/test_project_management_dev.py` (14 tests, all 24 spec-delta
scenarios) ran against the deployed dev stack with `GALAXY_RUN_CLOUD_TESTS=1`, secrets read
from Secrets Manager at run time, credentials verified (account 203407759531).

**Result: 14 passed / 0 failed (156.72s).** Teardown verified clean (0 customer-a/b projection
rows remaining; delivery queue drained; DLQ purged of the one stale throwaway — see below).

Getting there took three attempts; the first was blocked by a production defect (now fixed),
the next two exposed **test-harness defects** (now fixed). Full history:

### Attempt 1 — blocked by PM-DEFECT-2 (production, FIXED by devops `793b4d7`)

**Result: 1 passed / 13 errors.** The setup leg passed; all 13 functional legs errored in the
shared `project_a` fixture (no customer project appeared within 240s).

**PM-DEFECT-2 (blocker, owner devops-engineer) — root cause.** The product-ordering API's
`GALAXY_AUTH_AUDIENCE` did not include the project-management M2M client id
(`68htmahb3d6dfbujf6g59b2792`). The consumer reads the current order back with its **own** M2M
token (`order_client.py` — the service-ordering precedent), so the read answered **401
`InvalidAudience`** → classified transient → 5 redeliveries → DLQ; the event-fed projection
never materialized. Evidence: consumer logs (`product-order read failed` → `failed-transient`),
the DLQ contents, and a manual token repro (PO read 401; party-account 200 and hub publish OK
with the same token). `infra/lib/product-ordering-stack.ts` built the audience from an explicit
prop list with no `projectManagementM2mClientId` prop; design.md Migration Plan step 3's
"folds into `GALAXY_AUTH_AUDIENCE` automatically" claim is true for the **hub** audience
(derived from `PUBLISHER_REGISTRY`) but was false for the product-ordering API audience.

**Fix (devops-engineer, commit `793b4d7`, board m-0915/m-0916):** added a
`projectManagementM2mClientId` prop to `ProductOrderingStack` (from the ComponentIdentities
`projectManagementClientId` output) appended to the API function's `GALAXY_AUTH_AUDIENCE`;
redeployed `Galaxy-dev-ProductOrdering` (UPDATE_COMPLETE). Verified: the PM M2M token now gets
**HTTP 200** on the PO read-back (was 401); DLQ redriven, customer-a events processed, no new
`InvalidAudience`. (The design-correction addendum is routed to technical-designer, board
m-0917 — not a test blocker.)

### Attempts 2–3 — test-harness defects (FIXED in the suite)

With the audience fixed, the event path worked (the project materialized) but three
**test-harness** defects surfaced. All are in `tests/integration/test_project_management_dev.py`
(test code only — no production code touched):

1. **`_consumer_function_name` missed the consumer (pagination).** `ListFunctions` is **not**
   botocore-paginatable and returns 50/page with a `Marker`/`NextMarker` cursor; the dev account
   carries ~90 functions, so the PM consumer sits beyond page 1 and a single `list_functions()`
   call silently missed it (the first attempt used `get_paginator`, which raised
   `OperationNotPageableError`). **Fix:** walk the `Marker`/`NextMarker` cursor manually.
2. **The DSQL connector could not import in the local test venv (venv-metadata corruption).**
   The dev `.venv` was **corrupted**: the `METADATA`/`RECORD`/`WHEEL` files had been stripped from
   ~50 of 74 `dist-info` dirs (dirs modified ~Dec 9 03:44; `pydantic`'s were intact), so
   `importlib.metadata.version()` — and therefore `psycopg.__version__` — returned `None`.
   `psycopg-pool`'s `_compat` does `psycopg.__version__.split(...)` at import and crashed with
   `'NoneType' object has no attribute 'split'`, breaking the `aurora_dsql_psycopg` import — and
   therefore the admin DSQL connection the suite uses for its setup purge / teardown cleanup — so
   **the cleanup never ran** and stale projection rows accumulated across runs (the event leg then
   saw a pre-existing project that the run's order merely *joined*: zero fresh create events, and
   a wrong milestone count). The deployed Lambdas bundle their own resolved deps and are
   **unaffected**. **Fix:** the venv was **repaired** with `uv sync --all-packages --reinstall`
   (metadata restored; `psycopg.__version__` correct again; unit/contract/security suites green),
   plus a **defensive test-env shim** at the top of the suite that restores a parseable
   `psycopg.__version__` before any connector import if the metadata is ever stripped again.
   Verified: the DSQL connect succeeds and teardown leaves 0 rows.
3. **Stale projection state broke the find-or-create assertions.** Even with the connector
   fixed, a pre-existing customer-a project (left by the DLQ redrive / earlier runs) made the
   run's order *join* it — suppressing the fresh `CustomerProjectCreateEvent` (event leg saw 0)
   and inflating the milestone count. **Fix:** `order1` now purges any pre-existing
   customer-a/b projection rows (the same idempotent delete the teardown uses) before submitting,
   so the suite starts from a clean projection. Verified: teardown leaves 0 rows.

### Observation — corrupted dev test venv (test-env; NOT a production defect; REPAIRED)

The root cause of harness defect #2 was a **corrupted dev `.venv`**: the `METADATA`/`RECORD`/`WHEEL`
files had been stripped from ~50 of 74 `dist-info` dirs (external to this change — the dirs were
modified ~Dec 9 03:44; the unit suite was 239/239 green on 2026-12-08, before the corruption).
Symptoms: `importlib.metadata.version()` returned `None` for most packages, so `psycopg.__version__`
was `None` (breaking the `aurora_dsql_psycopg` import) **and** `moto` crashed building
`LooseVersion(None)` in `is_responses_0_17_x()` (breaking every moto-backed unit/contract/security
test). **Not** a production defect (the Lambdas bundle their own deps) and **not** a
psycopg/psycopg-pool version incompatibility per se — a venv-metadata defect.

**Repair (done this run):** `uv sync --all-packages --reinstall` restored the metadata; verified
`importlib.metadata.version()` correct and **unit 239 / contract 59 / security 23 all green** after
the repair. A defensive `psycopg.__version__` shim remains at the top of the cloud suite (a no-op on
a healthy venv) in case the metadata is stripped again.

**Flagged for the factory (board m-0919):** the corruption was external and could recur; the
**service-ordering** dev suite (the cited cleanup precedent) uses the same `db.transaction` admin
connection and the same moto-backed tests, so it is equally exposed. Recommend the factory track the
venv health (or a `uv sync --reinstall` runbook step) so dev integration suites do not silently lose
their DSQL cleanup / moto mocking. Not blocking this change (repaired + suites green).

### Cleanup performed (handoff-permitted)

The one stale throwaway DLQ message — `a57bc254` (order `06ab4fa6`, externalId
`cpq-tpl-ott-dia-3site-36`, relatedParty `party-acme`, an unregistered customer) — retried and
DLQ'd as expected; it was **purged** from `galaxy-eventhub-project-management-dlq` (DLQ now 0).
The CPQ simulator templates `tpl-ott-dia-3site` / `tpl-ott-dia-revision` /
`tpl-ott-dia-3site-invalid` still carry the `party-acme` **default** relatedParty (the suite
re-points `tpl-ott-dia-3site` to customer-a during setup and restores the default in teardown);
that is the templates' original seed state, not a regression.

**Non-blocking observation (backend-developer, optional):** the consumer's transient-failure
logs carry no underlying HTTP status/reason (`product-order read failed` WARNING has no status;
the handler WARNING carries only `error_type=TmfApiError`) — diagnosing PM-DEFECT-2 required a
manual repro. Consider logging the mapped status/reason on the transient path.

---

## Real-AWS leg (post-deploy — superseded by the section above)

Task **8.3** (`tests/integration/test_project_management_dev.py` — the real-AWS integration
suite: CPQ order -> project appears; second order joins; redelivery effect-free; per-site
roll-up; cancellation; jeopardy seeding via the forward seam; scoping legs; the event leg)
**runs after the deploy (task 9.1)** — it needs the deployed stack and real IAM (moto cannot
catch IAM gaps). It was run on 2026-12-09 (see the section above): **PASS — 14/14** after
PM-DEFECT-2 (fixed), the test-harness fixes (pagination + setup purge + a defensive psycopg
shim), and the dev-venv repair.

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

- Every one of the 24 spec-delta scenarios has >= 1 passing test (pre-deploy: unit + contract +
  security), **and all 24 are re-proven against the deployed dev stack by the real-AWS leg
  (task 8.3): 14/14 passing.**
- All suites green: unit 239, security 23 (incl. real-Cedar), contract 59 (Schemathesis),
  **real-AWS integration 14 (task 8.3)** — re-confirmed after the dev-venv repair.
- Coverage 91% (>= 80%) on `project_management`, error paths covered.
- Dependency audits run (initial stage); every npm finding justified (dev/build tooling, no
  non-breaking fix); pip-audit clean.
- PM-DEFECT-1 (major) fixed and regression-verified; **PM-DEFECT-2 (blocker, product-ordering
  audience) fixed by devops `793b4d7` and re-verified (task 8.3 14/14)**; no open
  blocker/major defect.
- The corrupted dev test venv (external to this change) was repaired; the defensive psycopg shim
  and the setup purge keep the cloud suite re-runnable.

Per the verdict rules (PASS requires all suites green, coverage >= 80% and no open
blocker/major defect), the test verdict is **PASS**. Task 8.3 (the post-deploy real-AWS leg)
has run and passed; **the change is test-complete and ready to archive.**
