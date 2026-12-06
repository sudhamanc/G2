# Test report: add-cpq-simulator

Verdict: **PASS** (re-test after fixes b5239fd, 0220b24, 2862a86 — the contract-conformance
suite is green, TEST-CPQ-1/2 resolved, no regression on any sibling suite, coverage above threshold;
task **7.5** real-AWS integration suite added and green against dev — 13/13)
Run: 2026-12-06T20:17:24Z · git 2862a86 · branch `change/add-cpq-simulator`
(First run: 2026-12-06T20:00:43Z · git f1e6dce · verdict FAIL on TEST-CPQ-1/2 — see § Defects.)
7.5 run: 2026-12-06 · post-deploy (git d37ccf4 + 1eadf64) · `GALAXY_RUN_CLOUD_TESTS=1`.

Scope: build group 7 test hardening — tasks **7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 7.7**.
Task **7.5** (real-AWS integration suite `tests/integration/test_cpq_simulator_dev.py`) ran
after deploy 9.1 / smoke 9.2 and is **ticked** (see § Real-AWS integration).

The specs are the oracle. Every `#### Scenario:` in `specs/simulators/spec.md`
(8 requirements, **27 scenarios**) is mapped to at least one automated test below.

---

## Traceability

Result key: ✅ pass · ❌ fail (open defect) · ⏸ pending (deploy-gated).

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 1 | Submits TMF622 product orders | Multi-site order is submitted synchronously | `simulators/cpq/tests/test_submissions.py::test_multi_site_order_is_submitted_synchronously` | ✅ |
| 2 | Submits TMF622 product orders | Recorded order carries TMF622 resource shape | `test_submissions.py::test_multi_site_order_is_submitted_synchronously` (@type + item action) · `tests/contract/test_cpq_tmf622_conformance.py::test_tmf622__happy_template_builds_a_valid_product_order` | ✅ |
| 3 | Submits TMF622 product orders | Target rejects the order with a validation error | `test_submissions.py::test_target_rejects_the_order_with_a_validation_error` | ✅ |
| 4 | Submits TMF622 product orders | Submission publishes no hub event | `test_submissions.py::test_submission_publishes_no_hub_event` | ✅ |
| 5 | Supports an asynchronous submission mode | Asynchronous submission is recorded | `test_submissions.py::test_asynchronous_submission_is_recorded` | ✅ |
| 6 | Supports an asynchronous submission mode | Same order over both channels keeps one identity | `test_submissions.py::test_same_order_over_both_channels_keeps_one_identity` · `tests/stubs/order-intake/tests/test_recorder.py::test_sync_then_async_keeps_one_identity` | ✅ |
| 7 | CPQ submissions are idempotent | Duplicate submission returns the original result | `test_submissions.py::test_duplicate_submission_repeats_the_last_identity` · `tests/stubs/order-intake/tests/test_sync_endpoint.py::test_duplicate_idempotency_key_returns_the_original_result` | ✅ |
| 8 | CPQ submissions are idempotent | Retries reuse the idempotency key | `test_submissions.py::test_retries_reuse_the_idempotency_key` | ✅ |
| 9 | CPQ submissions are idempotent | Different templates get distinct identities | `test_submissions.py::test_different_templates_get_distinct_identities` · `test_domain.py::test_different_templates_get_distinct_identities` | ✅ |
| 10 | Supports scripted scenarios | Invalid-payload scenario produces a recorded rejection | `test_submissions.py::test_invalid_payload_scenario_records_the_rejection` | ✅ |
| 11 | Supports scripted scenarios | Duplicate-submission scenario exercises deduplication | `test_submissions.py::test_duplicate_submission_repeats_the_last_identity` | ✅ |
| 12 | Supports scripted scenarios | Revision scenario amends an in-flight order | `test_submissions.py::test_revision_scenario_amends_an_in_flight_order` | ✅ |
| 13 | Supports scripted scenarios | Cancellation scenario sends the TMF622 cancellation | `test_submissions.py::test_cancellation_scenario_sends_the_tmf622_cancellation` | ✅ |
| 14 | Supports scripted scenarios | Downstream error scenario retries per policy | `test_submissions.py::test_downstream_error_scenario_retries_per_policy` | ✅ |
| 15 | Supports scripted scenarios | Same seed replays identically | `simulators/cpq/tests/test_determinism.py::test_same_seed_replays_identically__downstream_error` · `::test_same_seed_replays_identically__happy` | ✅ |
| 16 | Configurable without redeployment | Live scenario switch during a run | `test_config_handlers.py::test_live_scenario_switch_during_a_run` | ✅ |
| 17 | Configurable without redeployment | Invalid configuration is rejected | `test_config_handlers.py::test_invalid_failure_rate_is_rejected_and_previous_kept` · `::test_negative_latency_is_rejected` | ✅ |
| 18 | Configurable without redeployment | Target endpoint is repointed with no code change | `test_config_handlers.py::test_valid_target_url_is_accepted` (base-URL repoint) | ✅ |
| 19 | Control API is admin-protected | Unauthenticated caller is rejected | `test_router_auth.py::test_unauthenticated_caller_is_rejected_with_no_state_change` | ✅ |
| 20 | Control API is admin-protected | Caller without the admin role is forbidden | `test_router_auth.py::test_caller_without_the_admin_role_is_forbidden` | ✅ |
| 21 | Control API is admin-protected | Admin is authorized | `test_router_auth.py::test_admin_is_authorized` | ✅ |
| 22 | History is retrievable and resettable | Submission is retrievable by id | `test_history.py::test_submission_is_retrievable_by_id` | ✅ |
| 23 | History is retrievable and resettable | Collection retrieval reports totals | `test_history.py::test_collection_retrieval_reports_totals` | ✅ |
| 24 | History is retrievable and resettable | Reset clears the history | `test_history.py::test_reset_clears_the_history` | ✅ |
| 25 | History is retrievable and resettable | Seeded replay is deterministic | `test_determinism.py::test_same_seed_replays_identically__downstream_error` · `::test_seed_change_changes_the_recorded_pattern__downstream_error` | ✅ |
| 26 | Publishes API description + TMF622 payloads | Deployed control API matches the published description | `tests/contract/test_cpq_simulator_contract.py::test_cpq_simulator_api_conforms_to_contract` (Schemathesis) · `::test_cpq_simulator__fields_selection__submissions_keep_identity_fields` · `::test_cpq_simulator__fields_selection__templates_keep_identity_fields` | ✅ (re-test; was ❌ on defects **TEST-CPQ-1**, **TEST-CPQ-2** — both RESOLVED) |
| 27 | Publishes API description + TMF622 payloads | Order payloads conform to the TMF622 schema | `tests/contract/test_cpq_tmf622_conformance.py::test_tmf622__recorded_submissions_conform_to_the_published_schema` · builder + mutation-check tests | ✅ |

**27 / 27 scenarios pass.** Scenario 26 (contract conformance) went green on
re-test after the fixes (b5239fd, 0220b24); the suite is stable across two
consecutive randomized Schemathesis runs.

---

## Suites

| Suite | Command | Passed | Failed | Skipped | Notes |
|---|---|---|---|---|---|
| CPQ simulator unit + determinism | `uv run pytest simulators/cpq/tests -q` | 201 | 0 | 0 | incl. 3 determinism tests (7.3); +4 tests from the TEST-CPQ-1/2 fixes |
| Order-intake stub unit | `uv run pytest tests/stubs/order-intake/tests -q` | 25 | 0 | 0 | |
| **7.1** Contract (Schemathesis) | `uv run --with schemathesis pytest tests/contract/test_cpq_simulator_contract.py -q` | 13 | 0 | 0 | ✅ re-test green (was 10/3); stable across 2 randomized runs |
| **7.2** TMF622 conformance | `uv run --with jsonschema pytest tests/contract/test_cpq_tmf622_conformance.py -q` | 20 | 0 | 0 | builder + recorded + mutation checks |
| **7.4** Security | `uv run pytest tests/security/test_cpq_simulator_security.py -q` | 36 | 0 | 0 | (a)–(e) all green |
| **7.6** pip-audit | `uv run --with pip-audit pip-audit --strict --no-deps -r <non-editable>` | — | 0 vulns | — | clean |
| **7.6** npm audit | `npm audit` | — | 22 (pre-existing) | — | see § Dependency audits |
| Real-AWS integration (**7.5**) | `GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_cpq_simulator_dev.py -q` | 13 | 0 | 0 | ✅ green against dev (post-deploy, git d37ccf4); see § Real-AWS integration |

Combined `tests/contract + tests/security` re-run: **17 failed, 257 passed, 2 skipped** —
the 17 are the **pre-existing** `test_service_catalog_security.py` failures
(cross-module interference that exists without any CPQ module present; see
§ Notes); **zero** CPQ tests fail, and no CPQ test breaks any other module.
(First run: 20 failed / 254 passed — the 3 CPQ-contract failures are now fixed.)

---

## Real-AWS integration (task 7.5)

`tests/integration/test_cpq_simulator_dev.py` — 13 tests, **13 passed** against the
deployed dev environment (`GALAXY_RUN_CLOUD_TESTS=1`, profile `aws-toolkit`, region
us-east-2; run after deploy 9.1 / smoke 9.2, git d37ccf4). Secrets (the seeded users'
passwords) are read from **Secrets Manager at run time** — never hard-coded (TM-06);
the suite never reads the simulator's own M2M secret (the deployed simulator exchanges
it internally). The module fixture resets the simulator before/after the run and leaves
the environment pointed at the stub receiver (ready for the next run and the change-9
repoint). Re-runnable; stable across consecutive runs (no flakes observed).

| # | Check (task 7.5) | Test | Spec scenario(s) proven on the deployed stack | Result |
|---|---|---|---|---|
| 1 | Admin `happy` submission → 201 recorded with the order id at the stub, 3 `place` entries, TMF622 shape, exactly one order | `test_happy_submission_recorded_with_order_id_at_the_stub` | 1 Multi-site order is submitted synchronously · 2 Recorded order carries TMF622 resource shape | ✅ |
| 2 | Idempotent re-submit (same control key) → original result; `duplicate-submission` scenario repeats the target-facing identity; one order at the stub | `test_idempotent_resubmit_returns_original_result_one_order` | 7 Duplicate submission returns the original result · 11 Duplicate-submission scenario exercises deduplication | ✅ |
| 3 | `invalid-payload` → recorded `rejected`/400, one attempt, TMF error names the item | `test_invalid_payload_scenario_records_400_no_retry` | 3 Target rejects the order with a validation error · 10 Invalid-payload scenario produces a recorded rejection | ✅ |
| 4 | `downstream-error` at 100% → `failed`, attempts=3, all injected, stable identity reused | `test_downstream_error_retries_with_same_key_attempt_count_recorded` | 14 Downstream error scenario retries per policy · 8 Retries reuse the idempotency key | ✅ |
| 5 | Async (SQS) → `channel: async` + `AsyncAcceptance`; queue drains; stub recorder dedupes on `externalId` (no second order) | `test_async_channel_recorded_and_stub_recorder_dedupes` | 5 Asynchronous submission is recorded · 6 Same order over both channels keeps one identity | ✅ |
| 6 | Config guards: `failureRate: 150` → 400 previous kept; metadata-range `targetUrl` → 400 previous kept | `test_invalid_config_rejected_previous_kept` | 17 Invalid configuration is rejected (deployed SSRF guard, T-4) | ✅ |
| 7 | `targetUrl` repointed stub → identity API (no code change): next submission answered by the NEW endpoint (4xx), repointed back | `test_target_repoint_no_code_change` | 18 Target endpoint is repointed with no code change | ✅ |
| 8 | Reset → empty collection, `X-Total-Count: 0`, seeded config restored (`targetUrl` null) | `test_reset_clears_history` | 24 Reset clears the history | ✅ |
| 9 | Determinism: reset → run → reset → run (seed `det-B`, 50% failure) → identical attempt logs | `test_determinism_reset_run_reset_run_identical_attempt_logs` | 15 Same seed replays identically · 25 Seeded replay is deterministic | ✅ |
| 10 | Auth: no token → 401 (no submission recorded); `galaxy-pm` → 403 (scenario unchanged); `galaxy-admin` → 200 | `test_unauthenticated_caller_is_rejected_with_no_state_change` · `test_caller_without_the_admin_role_is_forbidden` · `test_admin_is_authorized` | 19 Unauthenticated caller is rejected · 20 Caller without the admin role is forbidden · 21 Admin is authorized | ✅ |
| — | Environment left pointed at the stub; final happy submission completes | `test_environment_left_pointed_at_the_stub` | (handoff closing requirement) | ✅ |

The real-IAM legs moto cannot catch all passed on the first green run: the simulator's
DynamoDB/SQS/Secrets Manager grants, the cross-stack `sqs:SendMessage` grant, the stub
recorder's SQS event source (the queue drained and the recorder deduped — first
end-to-end proof of the async leg), and the handler-side Cognito admin gate with real
`galaxy-admin`/`galaxy-pm` tokens.

**One test-side defect found and fixed during the run (not a product defect):** the
first run failed `test_happy_submission_recorded_with_order_id_at_the_stub` because the
test compared `record.externalId` against the raw TMF622 `externalId` **array** — the
field is an array of `ExternalIdentifier` entries, so the test now reads the entry's
`id`. Fixed in the same commit; the re-run is 13/13 green.

---

## Coverage

Threshold: **80% lines** on changed packages (`cpq_simulator`, `stub_order_intake`).
Measured over the unit + determinism suites (`uv run pytest simulators/cpq/tests
tests/stubs/order-intake/tests --cov=cpq_simulator --cov=stub_order_intake`); the
contract / conformance / security suites exercise the same packages further in
their own processes. Re-measured on re-test (git 2862a86) after the fixes.

| Package | Lines % | Notes |
|---|---|---|
| `cpq_simulator` | **94.7%** (1033/1091) | ✅ ≥ 80% |
| `stub_order_intake` | **92.1%** (245/266) | ✅ ≥ 80% |

Per-module (`cpq_simulator`): `router.py` 94%, `domain.py` 97%, `store.py` 98%,
`target_client.py` 97%, `url_guard.py` 96%, `m2m.py` 97%, `seed.py` 100%,
`config.py` 91%, `deps.py` **79%**. The only sub-80% module is `deps.py` — its
uncovered lines are the production-only lazy `boto3` construction paths
(`get_store`/`get_target_client`/`get_token_provider`/`get_secrets`/`get_sqs`/
`get_events` building real clients), which tests replace with fakes by design.
Package-level coverage is well above the threshold.

Per-module (`stub_order_intake`): `handler.py` 90%, `recorder.py` 93%,
`router.py` 94%, `store.py` 96%, `validation.py` 94%, `deps.py` 80%.

---

## Defects

| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Owner | Status |
|---|---|---|---|---|---|---|---|---|---|
| **TEST-CPQ-1** | **major** | 26 — Deployed control API matches the published description | `uv run --with schemathesis pytest tests/contract/test_cpq_simulator_contract.py -q -k fields_selection` | A `fields=` selection still returns every `required` identity field (`id`, `href`, `@type`), so the projection can never violate the declared schema (delivered platform convention: `services/product-catalog/src/product_catalog/specifications.py` `_IDENTITY_FIELDS`/`_REQUIRED_FIELDS` are always kept). | ~~`GET /submissions?fields=status` returns an item with **only** `status`; `GET /templates?fields=name` returns only `name` — `id`/`href`/`@type` are dropped, violating `Submission.required` / `OrderTemplate.required`. A generated API client fails to parse the body.~~ | `simulators/cpq/src/cpq_simulator/router.py` (`_select_fields`) | `backend-developer` | ✅ **RESOLVED** — fix b5239fd: `_select_fields` always keeps the resource's required-field tuple (`TEMPLATE_REQUIRED_FIELDS` = id, href, @type, name; `SUBMISSION_REQUIRED_FIELDS` = id, href, @type) at all four call sites; new unit tests pin the behavior; both `fields_selection` contract tests green on re-test. |
| **TEST-CPQ-2** | minor | 26 — Deployed control API matches the published description | `uv run --with schemathesis pytest tests/contract/test_cpq_simulator_contract.py -q` (PUT /config, generated case `failureRate: 2.2250738585072014e-308`) | A schema-valid `failureRate` (number 0–100) is accepted (200) or rejected with a TMF 400 — never a 500. | ~~`PUT /config` answers **500** `InternalServerError`: `decimal.Underflow` in `store._ddb_value` → boto3 `DYNAMODB_CONTEXT.create_decimal` cannot represent a denormalized double. Contained (previous config kept), but a 500 on valid input.~~ | `simulators/cpq/src/cpq_simulator/store.py` (`_ddb_value`) / `router.py` (`_put_config` boundary) | `backend-developer` | ✅ **RESOLVED** — fix 0220b24: `store._ddb_decimal` clamps Underflow → 0 and Overflow → the documented max via boto3's `DYNAMODB_CONTEXT.create_decimal` (the exact serializer check); a same-class 500 from a malformed `retryPolicy` now answers a TMF 400 naming the field; unit tests added; contract suite green and stable across repeated randomized runs. |

No open defects. Both fixes verified on re-test (git 2862a86): contract suite
13/13, unit suite 201 passed, TMF622 conformance 20 passed, security 36 passed,
determinism 3 passed.

### Contract-hygiene findings (not implementation defects — recorded, owner `technical-designer`)

These are the same finding class as the service-catalog suite's **TEST-SC-1**
(board red-flag m-0139): the contract promises a constraint the delivered
platform does not enforce. The contract suite excludes the corresponding
Schemathesis checks with documented justification; the closed-body checks they
guard are pinned by the unit suites.

- **`Idempotency-Key` `minLength: 1`** (on `IdempotencyKey` and
  `IdempotencyKeyOptional`): `galaxy_common.idempotency.resolve_idempotency_key`
  treats an **empty** header value as absent (the command then runs without
  idempotency protection), so an empty key is not rejected 400. → Schemathesis
  `negative_data_rejection` (ST201) excluded.
- **`externalId` collection filter has no pattern**: the handler boundary-binds
  it to `^[A-Za-z0-9._-]{1,64}$` (TM-CPQ-03), but the contract parameter declares
  only `minLength: 1`, so a schema-valid filter value outside the pattern is a
  correct 400. → Schemathesis `positive_data_acceptance` (ST202) excluded
  (along with the `fields=` allow-list, the `putConfig` injection-budget /
  async-channel guards, and the `createSubmission` referential guards, all
  covered by the unit suites).

### Notes

- **7.5 (real-AWS integration) ran after deploy 9.1 / smoke 9.2 — green.**
  `tests/integration/test_cpq_simulator_dev.py` runs against the deployed dev stack
  (real Cognito tokens, Secrets Manager, the deployed simulator + stub). It is
  **ticked**; see § Real-AWS integration. moto cannot catch the IAM gaps it verifies.
- **Pre-existing cross-module interference (not introduced by this change).** In a
  combined `tests/contract + tests/security` run, `test_service_catalog_security.py`
  fails 17 tests although it passes alone (19). Cause: every contract harness
  replaces the global `galaxy_common.handler.authenticate`, and the
  last-imported harness wins process-wide, so a module can run under another
  component's caller fake. This reproduces **without any CPQ module present**.
  The CPQ suites are insulated from it (each re-applies its own admin-caller fake
  and restores the previous one — `cpq_simulator_wsgi.admin_caller()`), and no CPQ
  test breaks any other module. Raised to the board as a test-infrastructure
  red-flag for the factory.

---

## Dependency audits (task 7.6)

- **pip-audit** (uv workspace, 51 non-editable third-party packages):
  **No known vulnerabilities.** The workspace-local packages (`galaxy-common`,
  `galaxy-cpq-simulator`, `galaxy-stub-order-intake`) are not on PyPI and are
  excluded (`--skip-editable` / requirements list).
- **npm audit**: **22 vulnerabilities, all pre-existing** — none introduced by
  this change (`package.json` / `package-lock.json` were last touched by
  factory-tooling commits, not by add-cpq-simulator, which adds no npm
  dependency). Breakdown:
  - **high** `tar` → `skills` → `@fission-ai/openspec` (dev-tooling chain; the
    OpenSpec CLI is a local dev tool, not a runtime/deployed dependency). The
    only fix is a **breaking downgrade** to `@fission-ai/openspec@2.0.0`, which
    contradicts AGENTS.md §3 (OpenSpec **2.3.0** pinned).
  - **moderate** the `jest` chain (`jest`, `@jest/*`, `babel-jest`,
    `babel-plugin-istanbul`, `glob`, `test-exclude`) — test tooling; fix is a
    jest upgrade.
  - **low/moderate** `aws-cdk-lib` → `minimatch` (infra build dependency; DoS via
    globstar amplification).
  - **Disposition:** recorded with justification (pre-existing, dev-tooling /
    infra-build, fixes are dependency upgrades outside a test-hardening task's
    write scope). Raised to the board for the factory / `devops-engineer` to
    track (upgrade jest + aws-cdk-lib when convenient; hold the OpenSpec pin per
    AGENTS.md until a non-breaking `tar` fix lands).

---

## Agent evals

None in this change (proposal scope — no agents, no MCP tools). The seam: the
published control-API contract is the future AgentCore Gateway MCP tool surface
(change 7). **Pending model profile** for any future eval set.

---

## Verdict rationale

- Every one of the 27 spec-delta scenarios has at least one automated test;
  **27 pass** (scenario 26 went green on re-test after fixes b5239fd / 0220b24).
  Task **7.5** adds a 13-test real-AWS integration suite that re-proves 18 of those
  scenarios against the deployed dev stack — all green (§ Real-AWS integration).
- Coverage: `cpq_simulator` 94.7%, `stub_order_intake` 92.1% — both ≥ 80%
  (re-measured on git 2862a86 after the fixes).
- pip-audit clean; npm audit findings pre-existing and justified.
- No open defects (TEST-CPQ-1 major and TEST-CPQ-2 minor both RESOLVED and
  verified). No regression: CPQ unit 201, stub 25, TMF622 conformance 20,
  security 36, determinism 3, contract 13, real-AWS integration 13 — all green;
  the only failures in a combined contract+security run are the 17 pre-existing
  service-catalog cross-module interference tests documented in § Notes (unrelated
  to CPQ).
- **PASS.** Task 7.5 (real-AWS integration) ran after deploy 9.1 / smoke 9.2 and is
  green (13/13); the deploy-gate is cleared. No open test-stage blockers.