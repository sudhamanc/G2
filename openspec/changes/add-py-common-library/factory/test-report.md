# Test report: add-py-common-library

Verdict: **PASS**
Run: 2026-12-04T13:34Z · git b9945cf (branch `change/add-py-common-library`) · Agent: test-engineer
Baseline run: 2026-12-04T13:09Z · git 0e9c7f4 (tasks 10.1–10.5). Regression pass after review-cycle-1 fixes (commits 9b4b31c, b9945cf) — see "Regression pass" below.

Scope note: the handoff cited "12 requirements / 27 scenarios"; the spec delta
actually contains **12 requirements / 28 scenarios** (verified with
`grep -c "^#### Scenario:" specs/py-common/spec.md` = 28). All 28 are traced
below. The library and sample-handler test suites were independently re-run
from a clean state; the build's reports were not trusted.

## Traceability

Every `#### Scenario:` in `specs/py-common/spec.md` mapped to at least one
passing automated test. All mapped tests pass (92 py-common + 6
sample-handler, re-run 2026-12-04).

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 1 | Correlation-aware structured logging | Inbound correlation id is inherited and echoed | `packages/py-common/tests/test_handler.py::test_correlation_inherited_and_echoed`; `tests/test_observability.py::test_inherited_echoed` | PASS |
| 2 | Correlation-aware structured logging | Missing correlation id is generated | `tests/test_handler.py::test_missing_correlation_generated`; `tests/test_observability.py::test_generated_when_missing` | PASS |
| 3 | Correlation-aware structured logging | Log records are machine-parseable | `tests/test_observability.py::test_records_parse_with_required_fields` | PASS |
| 4 | Correlation propagates across asynchronous boundaries | Published event carries the originating correlation id | `tests/test_events.py::test_envelope_carries_correlationid` | PASS |
| 5 | Correlation propagates across asynchronous boundaries | Asynchronous invocation carries the correlation id | `tests/test_observability.py::test_stamp_restore_roundtrip`; `::test_invoke_async_stamps_and_injects` | PASS |
| 6 | TMF base resource shape | Resource serialization includes identity fields | `tests/test_tmf.py::test_resource_identity_fields` | PASS |
| 7 | TMF base resource shape | Polymorphic resource carries base-type fields | `tests/test_tmf.py::test_polymorphic_base_type_fields` | PASS |
| 8 | TMF error model with standard status mapping | Validation failure maps to 400 | `tests/test_tmf.py::test_status_mapping[400-VALIDATION]`; `::test_map_exception_validation_error_maps_to_400`; `tests/test_handler.py::test_invalid_body_maps_to_400` | PASS |
| 9 | TMF error model with standard status mapping | Downstream timeout maps to 503 | `tests/test_tmf.py::test_status_mapping[503-DOWNSTREAM_UNAVAILABLE]`; `::test_map_exception_operational_error_maps_to_503`; `::test_map_exception_boto3_throttling_maps_to_503`; `tests/test_handler.py::test_mapped_downstream_exception_uses_mapped_status` | PASS |
| 10 | TMF error model with standard status mapping | State conflict maps to 409 | `tests/test_tmf.py::test_status_mapping[409-STATE_CONFLICT]`; `::test_map_exception_unique_violation_maps_to_409_already_processed`; `services/sample-handler/tests/test_handler.py::test_duplicate_external_id_under_different_key_409` | PASS |
| 11 | Unexpected failures are contained as TMF-shaped 500 | Unexpected exception yields a contract-shaped 500 | `tests/test_handler.py::test_unmapped_exception_contained_500` | PASS |
| 12 | Unexpected failures are contained as TMF-shaped 500 | Contained failure does not break the declared response set | `tests/test_handler.py::test_500_matches_tmf_error_shape` | PASS |
| 13 | Data access retries serialization conflicts with bounded jittered backoff | Transient conflict is retried and succeeds | `tests/test_db.py::test_transient_conflict_retried`; `services/sample-handler/tests/test_handler.py::test_scripted_occ_conflict_retried` | PASS |
| 14 | Data access retries serialization conflicts with bounded jittered backoff | Persistent conflict fails with a TMF-shaped error | `tests/test_db.py::test_persistent_conflict_503_after_bound` | PASS |
| 15 | Data access retries serialization conflicts with bounded jittered backoff | Retries are bounded in count | `tests/test_db.py::test_attempts_never_exceed_bound`; property: `tests/test_property.py::test_property_occ_attempts_never_exceed_bound` | PASS |
| 16 | State change and event commit atomically via the outbox | Committed transaction leaves both state change and outbox row | `tests/test_events.py::test_atomic_commit_both_rows` | PASS |
| 17 | State change and event commit atomically via the outbox | Failed transaction leaves no orphan event | `tests/test_events.py::test_rollback_no_orphan_event` | PASS |
| 18 | Event envelope follows the platform event convention | Published envelope carries required fields and extensions | `tests/test_events.py::test_envelope_fields`; property: `tests/test_property.py::test_property_envelope_required_fields` | PASS |
| 19 | Event envelope follows the platform event convention | Event payload carries TMF event fields | `tests/test_events.py::test_payload_fields` | PASS |
| 20 | Duplicate commands return the original result | Sequential duplicate returns the original result | `tests/test_idempotency.py::test_sequential_duplicate_returns_original`; `tests/test_handler.py::test_duplicate_returns_original_result`; `services/sample-handler/tests/test_handler.py::test_duplicate_returns_original_result` | PASS |
| 21 | Duplicate commands return the original result | Concurrent duplicates execute once | `tests/test_idempotency.py::test_concurrent_duplicates_execute_once` (two threads, moto DynamoDB) | PASS |
| 22 | Duplicate commands return the original result | Natural key acts as the idempotency key | `tests/test_idempotency.py::test_natural_key_dedupe` | PASS |
| 23 | Duplicate commands return the original result | Different keys are independent | `tests/test_idempotency.py::test_different_keys_independent` | PASS |
| 24 | Secrets never appear in logs, errors or events | Credential value is absent from logs and errors | `tests/test_secrets.py::test_credential_absent_everywhere`; `tests/test_handler.py::test_credential_absent_from_error_body`; property: `tests/test_property.py::test_property_secret_fixture_always_rejected` | PASS |
| 25 | Library is consumed as a workspace with zero tooling configuration | Root tooling covers the library automatically | Documented verification (task 10.4, below) — not a pytest case, per the design's test matrix | PASS (verified) |
| 26 | Library is consumed as a workspace with zero tooling configuration | A failing library test fails the root command | Documented verification (task 10.4, below) | PASS (verified) |
| 27 | Sample handler demonstrates the conventions end to end | Sample handler demonstrates correlation and TMF error shape | `services/sample-handler/tests/test_handler.py::test_correlation_in_logs_and_echoed`; `::test_invalid_body_maps_to_400_tmf_shape`; `::test_force_boom_contained_500` | PASS |
| 28 | Sample handler demonstrates the conventions end to end | Sample handler proves idempotent duplicate handling | `services/sample-handler/tests/test_handler.py::test_duplicate_returns_original_result` (one side effect, one outbox row, one published envelope, two identical results) | PASS |

**28/28 scenarios mapped, all mapped tests passing.**

## Task 10.2 — hypothesis property tests (added, committed)

New file `packages/py-common/tests/test_property.py` (6 property tests, all
passing):

| Property | Guarantee strengthened |
|---|---|
| `test_property_correlation_id_accepts_exactly_per_regex` | `resolve_correlation_id` returns the value verbatim iff it matches `CORRELATION_ID_RE`; otherwise a fresh valid id (never echoes the rejected value) — TM-02 |
| `test_property_any_in_charset_id_within_bound_is_accepted` | every string over `[A-Za-z0-9._-]` within 64 chars is accepted |
| `test_property_secret_fixture_always_rejected` | each fixture secret (AWS key id, ASIA key id, 40-char secret access key, bearer token, key=value secret) embedded at nesting depth 0–5 in a clean payload always raises `SecretLeakError` — TM-03/T-6 |
| `test_property_clean_payloads_pass` | clean payloads pass (guard is not a blanket rejection) |
| `test_property_envelope_required_fields` | for arbitrary valid `EventSpec`s: `specversion` 1.0, `type`/`source`/`subject` per convention, non-empty `id`, `correlationid` always, `orderid` iff set, `id` == payload `eventId`, four TMF payload fields |
| `test_property_occ_attempts_never_exceed_bound` | for arbitrary conflict scripts (0–12 entries) and bounds (1–6): attempts never exceed the bound; exhaustion raises `OccExhaustedError(attempts == max_attempts)`; every sleep within the full-jitter ceiling |

## Task 10.3 — threat-model code-stage carry-forward verifications

New file `packages/py-common/tests/test_carryforward.py` (6 tests, all
passing) plus the grep check:

- **(a) Principal-claim extraction (TM-01 carry-forward):**
  `test_carryforward_a_anonymous_fallback_not_spoofable_via_headers` — a
  request carrying spoofing headers (`x-principal`, `x-user-id`,
  `x-cognito-identity-id`, `authorization`, bare `sub`/`client_id` headers)
  plus **no** authorizer context resolves to `"anonymous"`;
  `test_carryforward_a_verified_claims_win_over_spoofing_headers` — verified
  `requestContext.authorizer.jwt.claims.sub` wins over spoofing headers;
  `test_carryforward_a_claims_read_only_from_authorizer_context` — top-level
  `claims` and authorizer-without-jwt lookalikes are not consulted.
  **PASS.** (Also covered by the build's
  `test_idempotency.py::test_resolve_principal_reads_only_verified_claims`.)
- **(b) Secret guard on stored bodies (TM-04 carry-forward):**
  `test_carryforward_b_secret_guard_blocks_before_persistence` — a
  secret-shaped body raises `SecretLeakError` **inside** the decorated
  function before persistence: the DynamoDB table stays empty, the key is not
  consumed, a retry re-executes (fail-closed direction 1);
  `test_carryforward_b_clean_body_persists_and_replays` — clean bodies persist
  and replay (guard is a backstop, not a blanket rejection);
  `test_carryforward_b_false_positive_tradeoff_documented_not_silent` — the
  broad 40-char pattern also blocks legitimate 40-char tokens, asserted
  explicitly (documented trade-off, direction 2; 39-char tokens pass).
  **PASS.**
- **(c) Grep checks (TM-05/TM-06):**
  - `galaxy_common.testing` imports outside test code: **one hit** —
    `services/sample-handler/src/galaxy_sample_handler/app.py:35` imports
    `InMemoryPublisher`, marked `# test-only (TM-05)`. This is the
    design-sanctioned exception: the design's Handlers table specifies "after
    commit, `InMemoryPublisher.publish(row.envelope)`" and the sample handler
    is test-only scaffolding, never deployed. **No violation** (recorded, not
    a defect).
  - Request-derived `invoke_async` targets: **no call sites** outside the
    library definition and tests; no service code invokes `invoke_async` at
    all in this change. **PASS.**

## Task 10.4 — zero-config tooling verification (both runs observed)

1. **Clean-checkout run:** `npm run check` (lint → typecheck → test across all
   discovered workspaces) — **exit 0**, all 4 workspaces passed each phase,
   including `packages/py-common` and `services/sample-handler`, with **zero**
   tooling-configuration changes (git diff shows no edits to root
   `pyproject.toml`, `package.json` or `scripts/workspace-tasks.mjs`).
2. **Deliberate-failure run:** a temporary failing test appended to
   `packages/py-common/tests/test_tmf.py` (ruff-clean) — `npm run check`
   **exit 1**, output names the failing workspace (`packages/py-common`) and
   the failing test
   (`FAILED tests/test_tmf.py::test_deliberate_failure_for_tooling_verification`,
   `1 failed, 92 passed`). The temporary test was reverted;
   `tests/test_tmf.py` is byte-identical to the committed version
   (`git diff` clean, 17 tests pass).

Both scenarios of the "Library is consumed as a workspace with zero tooling
configuration" requirement are therefore verified end to end.

## Regression pass (review-cycle-1 fixes, 2026-12-04T13:34Z, git b9945cf)

Re-ran the full suites independently after the two fix commits (9b4b31c
idempotency/handler, b9945cf db/events/testing/observability). No test was
renamed or removed (`git diff da81e13..b9945cf -- tests/` shows additions
only), so the traceability matrix above is unchanged; the six new regression
tests are recorded here.

### Full-suite re-run

| Suite | Passed | Failed | Coverage |
|---|---|---|---|
| `packages/py-common` pytest | 98 (92 baseline + 6 regression) | 0 | **92%** lines (778 stmts, 66 miss) |
| `services/sample-handler` pytest | 6 | 0 | **100%** lines |
| Root `npm run check` (4 workspaces) | all pass | 0 | — |

`mypy --strict src` clean on both workspaces (via `npm run check`). Coverage
remains ≥ 80% on both changed packages.

### The six new regression tests and the defects they catch

| Regression test | Catches | File |
|---|---|---|
| `test_idempotency.py::test_required_false_no_key_executes_core_without_idempotency` | **review-code-1 (major) / SEC-03** — `required=False` + no key raised `IdempotencyKeyError` (contained 500) instead of running the core | `tests/test_idempotency.py` |
| `test_idempotency.py::test_missing_idempotency_table_name_raises_clear_runtime_error` | review-code-4 — opaque `KeyError` at import → clear `RuntimeError` naming the variable | `tests/test_idempotency.py` |
| `test_idempotency.py::test_secret_in_response_headers_not_persisted` | SEC-02 — secret-shaped stored response *headers* persisted/replayed | `tests/test_idempotency.py` |
| `test_idempotency.py::test_clean_headers_pass_the_guard` | control — the header guard is a backstop, not a blanket rejection | `tests/test_idempotency.py` |
| `test_events.py::test_secret_in_orderid_extension_raises_and_writes_no_row` | SEC-01 — secret only in the caller-derived `orderid` extension bypassed the guard | `tests/test_events.py` |
| `test_db.py::test_migrate_commits_each_statement_in_its_own_transaction` | review-code-2 — `migrate()` never committed against a real `autocommit=False` connection | `tests/test_db.py` |

### Non-vacuity proof (mutation checks)

Each defect-catching regression test was proven non-vacuous by temporarily
reintroducing the exact defect in a scratch mutation, running the test (it
**failed**, as required), then restoring the source with `git checkout` (the
working tree was verified clean afterwards; the final suite re-run is green):

| Mutation (defect reintroduced) | Test | Result |
|---|---|---|
| `required=False` path calls the stamped-key decorator again | `test_required_false_no_key_executes_core_without_idempotency` | **FAILED** with `IdempotencyKeyError` — exactly the reviewer's reproduction |
| Guard reverted to `envelope["data"]` only | `test_secret_in_orderid_extension_raises_and_writes_no_row` | **FAILED** |
| Header guard removed from `_apply_guards` | `test_secret_in_response_headers_not_persisted` | **FAILED** |
| Lazy table resolution reverted to eager `os.environ[...]` | `test_missing_idempotency_table_name_raises_clear_runtime_error` | **FAILED** |
| `migrate()` reverted to bare `conn.execute` (no per-statement transaction) | `test_migrate_commits_each_statement_in_its_own_transaction` | **FAILED** |

The major fix (review-code-1/SEC-03) is proven non-vacuous by mutation: the
mutated code fails with the same `IdempotencyKeyError` the code reviewer
reproduced, and the restored code passes. `test_clean_headers_pass_the_guard`
is a control (asserts the guard does *not* over-block) and needs no mutation.

### Other review-cycle-1 fixes (no dedicated regression test; covered by existing suites)

- **review-code-3** (parse once, `ContextVar` pass-through): exercised by every
  updated gateway test — the core now receives the parsed request, so a broken
  wiring fails the whole idempotency suite.
- **review-code-7** (response header casing normalisation) and
  **review-code-8** (query first-value limitation, doc-only): nit-level;
  review-code-7 is exercised indirectly by the sample-handler response-header
  assertions. No dedicated test added (nits do not require one).
- **review-code-9** (`invoke_async` client typed via `LambdaClient` Protocol):
  typing-only, enforced by `mypy --strict`.
- **review-code-5** (`idempotency_table()` delegates to
  `create_idempotency_table()`): refactor; existing table-fixture tests cover it.
- **review-code-6** (`_rows_of` fallback shape): nit, currently unreachable;
  the migration tests exercise the real path.
- **review-code-10**: design-note only (no code change).

## Task 10.5 — full quality gate

| Gate | Command | Result |
|---|---|---|
| Root tooling | `npm run check` | **PASS** (exit 0; 4/4 workspaces × lint/typecheck/test) |
| Types (library) | `uv run mypy --strict src` (packages/py-common) | **PASS** — no issues in 9 source files |
| Types (sample) | `uv run mypy --strict src` (services/sample-handler) | **PASS** — no issues in 2 source files |
| Dependency audit | `uv export --no-emit-project --no-dev` + `uvx pip-audit -r` | **PASS** — "No known vulnerabilities found" (2026-12-04) |
| Spec validation | `npx openspec validate add-py-common-library --strict` | **PASS** — "Change 'add-py-common-library' is valid" |

## Suites

| Suite | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|
| `packages/py-common` pytest (6 hypothesis property + 6 carry-forward + 6 review-cycle-1 regression tests) | 98 | 0 | 0 | ~3.1 s |
| `services/sample-handler` pytest | 6 | 0 | 0 | ~0.8 s |
| Root `npm run check` (4 workspaces: health, sample-handler, py-common, infra) | all pass | 0 | 0 | ~2 min |

No flaky tests observed; no test needed a re-run. (Baseline run at 0e9c7f4:
92 py-common tests; the +6 are the review-cycle-1 regression tests.)

## Coverage

| Package | Lines % | Threshold | Notes |
|---|---|---|---|
| `galaxy_common` | **92%** (778 stmts, 66 miss) | ≥ 80% ✓ | per module: `__init__` 100, `db` 86, `events` 100, `handler` 89, `idempotency` 89, `observability` 100, `secrets` 92, `testing` 88, `tmf` 100 (baseline at 0e9c7f4: 91%) |
| `galaxy_sample_handler` | **100%** (36 stmts, 0 miss) | ≥ 80% ✓ | |

## Defects

None. No blocker, major or minor defects found. The single grep hit in
10.3(c) is the design-sanctioned `InMemoryPublisher` import in the test-only
sample handler (recorded above, not a defect).

## Agent evals

Not applicable — this change ships no ADK agents, MCP tools or model profiles
(design: "Agents and MCP: None").

## Observations (non-blocking)

- The handoff's scenario count (27) is off by one against the spec delta (28);
  all 28 are traced. No action needed — the spec is the oracle.
- `tests/` directories are not under `mypy --strict` (the root gate checks
  `src` only); the new test files follow the existing convention.