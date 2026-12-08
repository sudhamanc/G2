# Test report: add-integration-hub

Verdict: **PASS** (regression re-test, review-cycle-1 fix batch — CR-01/02/03/05/06 + SR-01/02/03 fixed and verified; see the top regression section). The build⇄ test cycle-1 regression (IH-01…IH-05) was **PASS**; the original build-group-8 run was **CHANGES_REQUESTED** on IH-01…IH-05.
Run: 2026-12-07 UTC · git `cafbddb` (branch `change/add-integration-hub`)
Scope: build group 8 test hardening — **local portions** of tasks **8.1, 8.2, 8.3, 8.5, 8.6**.
Task **8.4** (real-AWS / deployed-stack checks) is now **run against dev** — see the
[task 8.4 section](#task-84--real-aws-suite-against-the-deployed-dev-environment) below: the suite is
written, committed and **green (5/5, re-runnable)**, but the run surfaced one **major** product defect
(**IH-8.4-1** — the deployed stub never delivers its signed callback on Lambda), so the overall change
verdict is **CHANGES_REQUESTED** pending that fix.

The specs are the oracle. Every `#### Scenario:` in
`openspec/changes/add-integration-hub/specs/integration-hub/spec.md` (43 scenarios across 9
requirements) is mapped below to at least one automated test. The test-engineer cannot modify
production code, `contracts/**` or `infra/**`; the five defects found (IH-01…IH-05) are **reported,
not worked around** — each is pinned by a strict-`xfail` proof test that flips to a failure the
moment the owning developer fixes it.

---

## Task 8.4 — Real-AWS suite against the deployed dev environment

Verdict: **CHANGES_REQUESTED** — the suite is written, committed and **green against dev (5/5, re-runnable)**, and the hub's invoke path / callback receiver / delivery sweeper / health are verified on real AWS. But the run surfaced **one major product defect (IH-8.4-1)** in the deployed stub target — its signed-callback delivery never completes on Lambda — which blocks the literal "callback **from the deployed stub**" verification and breaks the demo's step 6. Legs 2–3 therefore verify the hub's receiver/sweeper with a **test-signed callback** (the demo's step-7 pattern) — a documented substitution, not a workaround that hides the defect.
Run: 2026-12-08 UTC · git `b3f43ad` (branch `change/add-integration-hub`) · `GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_integration_hub_dev.py -q` → **5 passed** (run twice — re-runnable).

### The suite — `tests/integration/test_integration_hub_dev.py` (new)

Marked `@pytest.mark.cloud` (skips unless `GALAXY_RUN_CLOUD_TESTS=1`). Config from `infra/cdk-outputs.dev.json` (IntegrationHub / IntegrationHubStub / ComponentIdentities / Foundation + Identity via the shared `identity_config`); TM-03 URL guard on every API URL; the caller M2M secret, the registry callback secret and the seeded users' passwords read from **Secrets Manager at run time** (TM-06). The module fixture seeds the registry entry + the two mappings + the demo auth secret idempotently (no soft-delete teardown — see IH-8.4-2).

| Leg | Task 8.4 item | Test | Result |
|---|---|---|---|
| 1 | the invoke path — DSQL IAM auth + the scoped `GetSecretValue` grant + the SSRF pinning transport to the deployed stub | `test_invoke_path_real_dsql_auth_secret_grant_and_ssrf_transport` | ✅ |
| 2 | the callback receiver — a real signed callback completing a real correlation row (exactly-once; replay acked duplicate; unsigned 401) | `test_signed_callback_completes_correlation_row_exactly_once` | ✅ (substituted — see IH-8.4-1) |
| 3 | the delivery sweeper — a fast-path delivery failure retried by the real 1-minute schedule | `test_delivery_sweeper_retries_undelivered_completion` | ✅ (substituted — see IH-8.4-1) |
| 4 | smoke — the health endpoint + one invoke round-trip against the stub target | `test_smoke_health_endpoint_responds`, `test_smoke_invoke_roundtrip_sync_operation` | ✅ |

Leg 1 exercises the whole invoke pipeline on real AWS: the M2M `hub_caller` gate + the registry read over **DSQL IAM auth**, the registry api-key secret fetched through the **scoped `GetSecretValue` grant** (inside the call, never in the response — asserted no secret value leaks), the **SSRF pinning transport** resolving + pinning the stub's public endpoint, the active mappings, the rate limit and the correlation registration — `200 {status: accepted, externalRef}`. This is the m-0015 lesson: every grant on the path is exercised for real (the deploy needed IAM fixes).

### Defects found by this run

| Id | Severity | Detail |
|---|---|---|
| IH-8.4-1 | **major** | The deployed stub target never delivers its signed callback — its daemon-thread POST is suspended when Lambda freezes the execution environment after the 202 and never completes. Verified: **0** `/callbacks` requests at the hub receiver over 24 h; the correlation row stayed `pending` indefinitely; a direct POST to the stub reproduces it. The stub's role **does** have `GetSecretValue` on the callback secret, so it is purely the freeze. Blocks the literal "callback from the deployed stub" legs and breaks the demo's step 6. Owner: **backend-developer** (`services/integration-hub-stub`). |
| IH-8.4-2 | minor | A soft-deleted registry entry blocks recreation with the same id: `DELETE` sets `deleted_at`, the live read filters `deleted_at IS NULL` (→ 404), but the `hub_system` primary key is still occupied, so `POST` hits the PK conflict → 409 `StateConflict`. This breaks the demo's claimed re-runnability ("the entry id is reused") and any suite that cleans up via the API. Owner: **backend-developer** (`services/integration-hub/src/integration_hub/registry.py` `create_system`). |

### Substitution note (legs 2–3)

Because the deployed stub cannot deliver its callback (IH-8.4-1), legs 2–3 deliver the real signed callback **signed by the test** — the demo's step-7 pattern (the same HMAC-SHA256-over-`"<timestamp>.<raw body>"` scheme, the same registry callback secret read from Secrets Manager, the same `/callbacks/{systemId}` receiver). This exercises the hub's receiver (HMAC verification, correlation, exactly-once, rejection) and the delivery sweeper (fast-path failure → real-schedule retry) end to end on real AWS — the hub is the change under test; the stub is test infrastructure. When IH-8.4-1 is fixed, legs 2–3 should be re-pointed at the stub's own callback (and the substitution removed).

### Re-runnability

The suite is re-runnable against the same dev state (verified — two consecutive green runs). The invoke fixture's finalizer deletes the correlation row it created: the stub's activation ids are **seeded** (`act-<sha256(seed:counter)>`), so a recycled stub environment resets its counter and would regenerate the same external ref, colliding with the prior run's still-pending row (the invoke's `attribute_not_exists(pk)` registration would return `duplicate-external-ref`). The registry entry + mappings + demo auth secret persist as stable test-scoped resources (no soft-delete teardown — IH-8.4-2).

---

## Regression re-test — review-cycle-1 fix batch (CR-01/02/03/05/06 + SR-01/02/03)

Verdict: **PASS** · Run: 2026-12-07 09:45 UTC · git `cafbddb` (branch `change/add-integration-hub`)

Full local suites re-run after the backend's review-cycle-1 fix batch (commits `187a0f8`, `8c5891d`,
`300b0ae`, `38ee824`, `21ed21f`/`f69b039`/`a1f0baa`, `4ea41ab`, `177d970`/`e3ee30c`, `711adf8`;
board m-0381). **All eight fixes are genuine, pinned by new tests, and broke nothing.** The only
residue was two lint regressions in the batch's own **test files** (F541 in `test_registry.py`,
unformatted `test_stub.py`/`test_onboarding.py`) — the backend's "ruff clean" claim covered `src`
only; fixed in-scope by the test-engineer (test files only, no behaviour change), suites re-run green.

### Fix verification (in the shipped code + new pinning tests)

| Finding | Commit | Fix verified | Pinning test(s) |
|---|---|---|---|
| CR-01 (blocker) — JWT audience read from `GALAXY_HUB_AUDIENCE_CLIENT_IDS` only; the stack sets `GALAXY_AUTH_AUDIENCE` (PKCE web client + caller ids) → every user token would 401 after deploy | `187a0f8` | `config.auth_config()` reads `GALAXY_AUTH_AUDIENCE` first, merges `GALAXY_HUB_AUDIENCE_CLIENT_IDS` as additional entries, order-preserving dedupe, empty-safe | U `test_config.py` ×6 (stack's exact env shape, merge/dedupe order, caller-ids-only backward compat, empty-env fail-closed, jwks derivation, HubConfig snapshot) |
| CR-02 (major) — stub read `STUB_*` env names while the deployed stack sets `GALAXY_*` → deployed stub never delivered its signed callback | `8c5891d` | Handler reads exactly `GALAXY_HUB_CALLBACK_URL` / `GALAXY_STUB_CALLBACK_SECRET_ARN` / `GALAXY_STUB_CALLBACK_SECRET` (test-only fallback) / `GALAXY_STUB_SEED`; local suites aligned to the same names | U stub `test_callback_url_and_signature_come_from_the_galaxy_env_names`, `test_callback_secret_arn_env_name_is_read`; `test_stub_e2e.py` + integration envs realigned |
| CR-03 (major) — test call forwarded a fixed per-actor idempotency key (`test-call:{actor}`); a deduping target returned the first call's stale result on re-test | `300b0ae` | Forwarded key is `test-call:{actor}:{correlation_id}` (unique per call); resubmission idempotency still served by the tmf_handler gateway before `create_test_call` | U `test_two_test_calls_by_one_actor_reach_the_target_as_distinct_operations` (two distinct operations recorded at the transport) |
| CR-05 (minor) — health-interval jsonb deviation undocumented | `38ee824` | Deviation recorded at `_SELECT_HEALTH_DUE` + `list_health_due` (docs-only; code re-review accepted, design note `e0fcce3`) | n/a (documentation) |
| CR-06 (minor) — dead code + `select_transport` seam dead in the shipped path | `21ed21f` | `RECEIVER_SECRET_ARNS`/`correlation_id_of` dropped; `run_invoke` routes through `transports.select_transport`; `RestTransport()`'s default is the same `PinnedHttpClient(resolver=deps.get_resolver())` the inline code built (behaviour-identical) | S F-03 redirect test adapted to the seam (`a1f0baa`) — passes; U invoke/transport suites green |
| SR-01 (minor) — malformed port (`https://host:abc`) and non-compilable `externalRefPath` surfaced as contained 500 | `4ea41ab` | `ssrf.parse_url` contains the port `ValueError` as `SsrfBlockedError`; `externalRefPath` compile-validated at save time | U `test_malformed_port_base_url_is_a_400_not_a_500`, `test_non_compilable_external_ref_path_is_rejected_at_save`, `test_malformed_port_is_blocked_not_a_raw_value_error[*]` |
| SR-02 (minor) — `_check_secret_arn` substring check let a mid-string namespace pass the app check only to fail IAM at fetch | `177d970`/`e3ee30c` | Check mirrors the prefix-based IAM grant: region + account + `secret:galaxy/dev/integration-hub/registry/<systemId>/` prefix (namespace wording kept in the message) | U `test_secret_arn_with_namespace_mid_string_is_rejected` (mid-string, wrong region, wrong account → 400, no row written) |
| SR-03 (minor) — completion poster used `urllib.request.urlopen`: followed redirects (re-sending the signed body) and accepted `http://` (cleartext) | `711adf8` | Poster is `http.client`-based: non-https → `(0, b'')` **before any connection** (sweeper bounded-retry path); 3xx returned as-is, never followed | U `test_delivery.py` ×4 (non-https sentinel proves no `HTTPSConnection` constructed; redirect returned not followed; success; failure → `(0, b'')`) |

### m-0381 risky-spot verification

1. **CR-01 audience merge order/dedupe — no duplicate/empty regression.** `GALAXY_AUTH_AUDIENCE`
   entries come first (stack shape: web client, then caller ids), `GALAXY_HUB_AUDIENCE_CLIENT_IDS`
   merges after; duplicates collapse; empty/whitespace parts dropped; empty envs → empty audience
   (fail-closed). Pinned by `test_audience_merges_the_hub_caller_ids_and_dedupes` (exact tuple
   order) and the caller-ids-only backward-compat test.
2. **CR-02 stub seed — unique within an environment, uuid path untouched.** Seeded ids are
   `sha256(seed:counter)`-derived with a per-environment counter: two fresh environments with the
   same seed produce the same id sequence, ids stay unique within one environment; without a seed
   the `act-<uuid>` path is unchanged. Pinned by `test_seed_env_makes_activation_ids_deterministic`
   and `test_without_seed_activation_ids_are_unique`.
3. **CR-06 select_transport wiring — behaviour-identical claim holds.** `select_transport` returns
   `RestTransport()` for non-queue operations; `RestTransport.__init__` defaults `http_client` to
   `PinnedHttpClient(resolver=deps.get_resolver())` — the exact object the removed inline code
   built. The F-03 redirect security test (adapted to the seam in `a1f0baa`) passes.
4. **SR-02 account fallback — accepted.** The delivered stack does not set `GALAXY_AWS_ACCOUNT_ID`,
   so the app check accepts any 12-digit account segment; the prefix-based IAM `GetSecretValue`
   grant (scoped to the real account) remains the boundary — the app check mirrors region +
   namespace prefix, which is what the finding asked for. The wrong-account test pins the
   configured-account case. No change requested.
5. **SR-03 poster — no redirect machinery, non-https rejected pre-connection.** `http.client` has
   no redirect handling; a 3xx is returned to the caller as-is. The non-https test installs a
   sentinel that raises if `HTTPSConnection` is constructed at all — proving `(0, b'')` returns
   before any connection for `http://`, `ftp://`, non-URL and empty inputs.

### Regression suite results (post-fix-batch)

| Suite | Command | Passed | Failed | Skipped/Xfail |
|---|---|---|---|---|
| Service unit (hub) | `uv run pytest services/integration-hub/tests -q` | 285 | 0 | 0 |
| Service unit (stub) | `uv run pytest services/integration-hub-stub/tests -q` | 12 | 0 | 0 |
| py-common | `uv run pytest packages/py-common/tests -q` | 163 | 0 | 0 |
| Contract (IH) | `uv run --with schemathesis pytest tests/contract/test_integration_hub_contract.py -q` | 73 | 0 | 0 xfail |
| Contract — full dir | `uv run --with schemathesis pytest tests/contract -q` | 329 | 0 | 1 skip |
| Security — full dir | `uv run pytest tests/security -q` | 121 | 0 | 2 (cloud-marked) |
| Integration local | `uv run pytest tests/integration/test_integration_hub_local.py -q` | 15 | 0 | 0 |
| Coverage run (C-first order) | contract + U + S + I in one run | 411 | 0 | 0 |

- Hub units grew 268 → **285** (+17: CR-01 ×6, CR-03 ×1, SR-01 ×4 incl. params, SR-02 ×1, SR-03 ×4,
  minus reorganisations); stub units 8 → **12** (+4 CR-02/CR-06 seed tests).
- **Lint / types:** `ruff check` + `ruff format --check` clean on **both** packages (hub and stub,
  including tests) and `mypy --strict src` clean (18 files) **after** the test-engineer's three
  test-file lint fixes (F541 `test_registry.py`; formatting `test_stub.py`, `test_onboarding.py`).
  The batch's own claim of "ruff clean" held for `src` only — the two test-file regressions are
  recorded here, fixed in test scope, **not** product defects. The `tests/` directory is not in the
  mypy gate (pre-existing error classes — workspace-package `import-untyped`, `FakeDSQL` exports —
  identical in untouched test files; unchanged by the batch).
- **Coverage (changed package):** `integration_hub` **87%** line coverage (was 86%) —
  `config.py` 76% → **96%** (CR-01 tests), `deps.py` 80% → **87%** (SR-03 tests), `registry.py` 91%,
  `router.py` 86%. Threshold 80% met.
- **`npx openspec validate add-integration-hub --strict`:** valid.
- **No flaky tests** — every suite green on the first run; no re-run was needed.

### Defects found in this regression

| Id | Severity | Status | Detail |
|---|---|---|---|
| IH-07 | minor | ✅ fixed by test-engineer (test scope) | Two lint regressions in the fix batch's test files: ruff F541 (f-string without placeholders, `test_registry.py:317`, from `177d970`) and unformatted `test_stub.py` (`8c5891d`) / `test_onboarding.py` (`300b0ae`). No behaviour impact; fixed in the test-engineer's write scope (test files only), suites re-run green. |

No product defect found in the fix batch. The eight fixes are genuine, the new tests pin the fixed
behaviour (not the implementation), and the full local suites are green.
---

## Regression re-test — defect fixes IH-01…IH-05 (build⇄test cycle 1)

Verdict: **PASS** · Run: 2026-12-07 UTC · git `dd7705e` (branch `change/add-integration-hub`)

Full local suites re-run after the backend's five defect fixes (IH-01…IH-05 — commits `490b7a4`,
`0f4c301`, `9c20c32`, proof-test flip `78ff8c5`). **All five fixes are genuine and broke nothing.**
The six strict-`xfail` proof-test decorators are removed (`78ff8c5`); the ten pinned cases now assert
the fixed behaviour and the contract suite is **73 passed, 0 xfail** (was 63 + 10 xfail).

### Fix verification (in the shipped code)

| Defect | Commit | Fix verified in shipped code | Verification |
|---|---|---|---|
| IH-01 (blocker) | `490b7a4` | `secrets.py`: `assert_no_secrets` exempts a well-formed AWS ARN (`_ARN_RE` **fullmatch**) from the `secret=value` pattern (`_SECRET_KV_RE`) **only**; the AKIA / bare-token / Bearer patterns are untouched. | A legitimate Secrets Manager ARN passes the guard; the guard is **not** weakened for the four cases called out below. |
| IH-02 (major) | `0f4c301` | `mappings.py`: `compile_expression` / `evaluate_expression` broaden the `except` **at the compile boundary only** (the `Jsonata()` constructor) to `Exception` → `InvalidMappingExpressionError`. | `compile_expression('!')` / `('~~~')` → `InvalidMappingExpressionError` (400), never 500. The `evaluate` step still catches only `JException`. |
| IH-03 (minor) | `9c20c32` | `router.py`: `_enum_param` validates `kind`/`mode`/`status`/`direction` against the contract enums. | Out-of-enum filter → 400. The router frozensets match the contract enums exactly (verified against `integration-hub.yaml`). |
| IH-04 (minor) | `9c20c32` | `router.py`: `_int_param` gains a `maximum`; **all four** list routes enforce `limit <= 1000`. | `limit=1001` → 400 (confirmed in code on every list route). |
| IH-05 (minor) | `9c20c32` | `router.py`: `_min_length_param` on `systemId`/`id` (contract `minLength: 1`). | Empty `systemId` filter → 400. |

### m-0356 risky-spot verification

1. **IH-01 ARN exemption scope — the guard is NOT weakened.** Adversarial probes of
   `assert_no_secrets`, diffed old (`ccd345b`) vs new:
   - **Real secret values** (`password=`/`token=`/`api_key=` KV strings and JSON blobs) → **still
     caught** (a real secret value is not a well-formed `arn:…` string, so the exemption never applies).
   - **AKIA / ASIA access-key ids** (standalone *and* inside an ARN string) → **still caught** (the
     AKIA pattern is not exempted).
   - **Bearer tokens** (standalone *and* inside an ARN string) → **still caught** (the Bearer pattern
     is not exempted).
   - **Secrets smuggled next to an ARN** (`"<arn> password=…"`, `"password=… <arn>"`) → **still
     caught** (the whole string is not a fullmatch ARN, so the exemption does not apply).
   - `RedactionFilter` **still masks ARNs** in logs (attribute- and message-based); the exemption is
     confined to `assert_no_secrets` and does not leak into the log filter.
   - **One narrow backstop edge (minor, non-blocking — see Defects §IH-06-obs):** a string that is
     *both* a well-formed ARN *and* carries a `password=`/`token=` KV inside the ARN **resource
     segment** (e.g. `arn:aws:secretsmanager:…:secret:password=hunter2`) now passes the backstop
     guard (pre-fix it was caught). It is **unreachable through the integration-hub API**: the
     registry's `_check_secret_arn` rejects any `secretArn` that is not a hub-namespace ARN (400) and
     `_check_inline_secrets` rejects inline secret keys (400 `InlineSecretValue`) — both run **before**
     the backstop — and the hub emits no events (D13), so there is no outbox path. Recorded as an
     accepted limitation consistent with the module's documented non-exhaustiveness (TM-03); raised
     for security-reviewer awareness. **Not** a defect in this change and **not** verdict-blocking.
2. **IH-02 compile-boundary `except` scope.** The broadened `except Exception` wraps **only** the
   `Jsonata()` constructor (compile). The `compiled.evaluate(data)` step still catches only
   `JException`, classifying guardrail codes → `MappingTimeoutError` and the rest →
   `MappingEvaluationError`. No guardrail classification regressed (`test_jsonata_guardrails.py`
   green within the 268 service tests).
3. **Empty enum value → 400.** `_enum_param` rejects an empty value (e.g. `kind=`) as out-of-enum →
   400. This matches the contract reading: `KindFilter`/`ModeFilter`/`MappingStatusFilter`/
   `MappingDirectionFilter` carry **no empty member**, so an empty value is out-of-enum.
4. **`limit` routes.** `maximum=1000` is enforced on **all four** list routes (`integrationSystem`,
   `integrationSystem/{id}/versions`, `mapping`, `openApiDescription`) — confirmed in code and by
   `limit=1001` → 400.

### Regression suite results

| Suite | Command | Passed | Failed | Skipped/Xfail |
|---|---|---|---|---|
| Contract (IH) | `uv run --with schemathesis pytest tests/contract/test_integration_hub_contract.py -q` | 73 | 0 | **0 xfail** |
| Contract — full dir | `uv run --with schemathesis pytest tests/contract -q` | 329 | 0 | 1 skip |
| Security — full dir | `uv run pytest tests/security -q` | 121 | 0 | 2 (cloud-marked) |
| Integration local | `uv run pytest tests/integration/test_integration_hub_local.py -q` | 15 | 0 | 0 |
| Service unit (hub) | `uv run pytest services/integration-hub/tests -q` | 268 | 0 | 0 |
| Service unit (stub) | `uv run pytest services/integration-hub-stub/tests -q` | 8 | 0 | 0 |
| py-common | `uv run pytest packages/py-common/tests -q` | 163 | 0 | 0 |

- **0 xfail** — the six strict-`xfail` decorators are removed; the ten pinned cases assert the fixed
  behaviour and pass (IH-01 ×2, IH-02 ×2, IH-03 ×4, IH-04 ×1, IH-05 ×1).
- **Lint / types:** every fix-touched file is `ruff check` / `ruff format` clean and `mypy --strict`
  clean (with each package's own config). The 182 repo-wide `ruff` findings and the `jsonata` /
  `botocore` `import-untyped` notes are **pre-existing** (present at `ccd345b`, in untouched
  packages) and are overridden/ignored per package config — not introduced by the fixes.
- **Coverage (changed packages):** `integration_hub` **85%** (`mappings.py` 86%, `router.py` 82%),
  `galaxy_common.secrets` **94%** — all ≥ 80% (threshold met).
- **No flaky tests** — every suite green on the first run; no re-run was needed.

---

## Traceability

Legend — test locations:
- **C** = `tests/contract/test_integration_hub_contract.py` + `integration_hub_wsgi.py` harness (test-engineer, new)
- **S** = `tests/security/test_integration_hub_security.py` (test-engineer, new)
- **I** = `tests/integration/test_integration_hub_local.py` (test-engineer, new)
- **U** = `services/integration-hub/tests/*` (developer unit suite)

Result column: ✅ pass · ⚠️ partial (leg defect-gated or deploy-gated) · ❌ fail (defect).

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 1 | System registry with TMF630-style management | Register a system | U `test_register_a_system`; C `…__create_returns_location_and_tmf_identity`; I `test_register_system_pointing_at_stub`; C `…__register_with_secret_reference__201` (IH-01 fixed — now passes). | ✅ |
| 2 | 〃 | Read a registry entry without the secret | U `test_read_a_registry_entry_without_the_secret`; C `…__complete_entry_with_secret_reference__readable` (IH-01 fixed — now passes). | ✅ |
| 3 | 〃 | Unauthenticated management is rejected | U `test_unauthenticated_management_is_rejected`; C `…__unauthenticated__401_tmf_shape_no_entry`, `…__unauthenticated_seam__401`. | ✅ |
| 4 | 〃 | A caller without the integration-engineer role is forbidden | U `test_caller_without_the_action_is_forbidden`; C `…__policy_deny__403_on_command_and_read`; S `test_a_f01_pm_denied_every_management_read_seeded_cedar`, `test_a_f01_reads_gated_even_with_a_seeded_entry`. | ✅ |
| 5 | 〃 | Reading an unknown registry entry returns a TMF 404 | U `test_get_system_unknown_is_404`; C `…__unknown_entry__404_tmf_shape`. | ✅ |
| 6 | 〃 | Invalid registration payload is rejected | U `test_invalid_registration_payload_is_rejected`; C `…__invalid_registration_no_base_url__400`. | ✅ |
| 7 | 〃 | Collection retrieval is paginated with totals | U `test_collection_is_paginated_with_totals`; C `…__collection_is_paginated_with_totals`. | ✅ |
| 8 | Generic connector transports | Sync call through the REST transport | U `test_sync_call_returns_completed`; I `test_invoke_sync_operation_completed`. | ✅ |
| 9 | 〃 | Callback operation returns accepted with an external ref | U `test_callback_operation_returns_accepted_with_external_ref`; I `test_invoke_happy_accepted_and_callback_completes`. | ✅ |
| 10 | 〃 | Polling operation completes from polled status | U `test_polling_completes_from_polled_status`; I `test_poll_path_pending_then_completed`. | ✅ |
| 11 | 〃 | Queue transport delivers the message | U `test_queue_transport_delivers_to_sqs`, `test_queue_transport_delivers_to_eventbridge`; I `test_queue_transport_sqs`, `test_queue_transport_eventbridge`. | ✅ |
| 12 | 〃 | Errors are classified retryable or non-retryable | U `test_every_row_of_the_classification_table`, `test_rest_error_classification`; I `test_invoke_reject_scenario_non_retryable`, `test_invoke_flaky_scenario_retryable`. | ✅ |
| 13 | 〃 | The hub does not retry beyond one immediate connection retry | U `test_connection_retries_at_most_once`. | ✅ |
| 14 | 〃 | Rate limit is enforced | U `test_rate_limit_is_enforced`, `test_bucket_initializes_at_burst_and_rejects_below_one`. | ✅ |
| 15 | 〃 | Idempotency key is forwarded and duplicates return the original result | U `test_duplicate_key_returns_the_original_result_without_a_second_call`, `test_rest_forwards_idempotency_and_correlation_headers`; I `test_test_call_idempotent_under_resubmission`. | ✅ |
| 16 | 〃 | Correlation id is propagated to the target | U `test_correlation_id_is_propagated_to_the_target`, `test_rest_forwards_idempotency_and_correlation_headers`. | ✅ |
| 17 | Mappings translate between TMF models and system payloads | Edit a mapping without deploy | U `test_activation_takes_effect_on_next_resolution`; I `test_mapping_edit_without_deploy`. | ✅ |
| 18 | 〃 | Agent-proposed mapping requires activation | U `test_proposed_mapping_is_not_used_by_calls`; I `test_create_and_activate_mappings`. | ✅ |
| 19 | 〃 | A new mapping version does not mutate the old one | U `test_new_version_does_not_mutate_the_old_one`. | ✅ |
| 20 | 〃 | An invalid mapping expression is rejected | U `test_invalid_expression_is_rejected_and_active_stays`; C `…__invalid_mapping_expression__400`; C `…__malformed_jsonata_expression__400_not_500[!]`/`[~~~]` (IH-02 fixed — now pass, 400 not 500). | ✅ |
| 21 | 〃 | Mapping evaluation exceeding the time limit fails the call | U `test_runaway_expression_raises_d1012_under_timeout`, `test_slow_expression_trips_the_timeout_with_no_partial_payload`. | ✅ |
| 22 | Live onboarding without a code deploy | Switch simulator to live URL with no deploy | I `test_simulator_to_live_switch_no_deploy` (no-invoke-path-cache leg); the patch API leg now passes end-to-end (IH-01 fixed). | ✅ |
| 23 | 〃 | Test call validates onboarding | U `test_test_call_audit_record`; I `test_test_call_success_and_error_legs`. | ✅ |
| 24 | 〃 | Test call is idempotent under resubmission | C `…__test_call_idempotent_under_resubmission`; I `test_test_call_idempotent_under_resubmission`. | ✅ |
| 25 | 〃 | Upload an OpenAPI description | U `test_upload_valid_description`, `test_upload_json_description`, `test_invalid_description_is_rejected`; C `…__invalid_openapi_description__400`. | ✅ |
| 26 | SSRF guard on all outbound calls | Call to a metadata address is rejected | U `test_metadata_address_rejected_with_no_network_request`; S `test_c_f03_metadata_address_rejected_with_no_network_request`. | ✅ |
| 27 | 〃 | Call to an unregistered host is rejected | U `test_unregistered_host_is_rejected`; S `test_c_f03_unregistered_host_rejected_at_invoke`. | ✅ |
| 28 | 〃 | Plain http endpoint is rejected | U `test_plain_http_is_rejected`; S `test_c_f03_plain_http_rejected`; C `…__http_base_url__400_ssrf_blocked`. | ✅ |
| 29 | 〃 | Re-resolution to a private address is rejected | U `test_public_to_private_re_resolution_is_rejected`; S `test_c_f03_public_to_private_re_resolution_rejected`. | ✅ |
| 30 | Callbacks are authenticated and correlated | Valid callback resolves the waiting work once | U `test_valid_callback_resolves_the_waiting_work_once`; I `test_invoke_happy_accepted_and_callback_completes`. | ✅ |
| 31 | 〃 | Unsigned callback is rejected | U `test_unsigned_callback_is_rejected`; I `test_invoke_unsigned_callback_rejected`; C `…__callback_unsigned__401`. | ✅ |
| 32 | 〃 | Stale signature outside the replay window is rejected | U `test_stale_signature_outside_the_replay_window_is_rejected`; S `test_g_callback_stale_timestamp_rejected`. | ✅ |
| 33 | 〃 | Unknown external reference is stored for audit | U `test_unknown_external_reference_is_stored_for_audit`; S `test_g_callback_unknown_ref_stored_for_audit_202`; C `…__callback_unknown_ref__202_stored_for_audit`. | ✅ |
| 34 | 〃 | Callback payload failing the response mapping is rejected | U `test_payload_failing_the_response_mapping_is_rejected`. | ✅ |
| 35 | 〃 | Callback for an unregistered system is rejected | U `test_callback_for_unregistered_system_is_rejected`; C `…__callback_unknown_system__404`. | ✅ |
| 36 | Registry entries declare endpoint, authentication, operations and policies | A complete entry is created and readable | U `test_register_a_system`; C `…__complete_entry_with_secret_reference__readable` (IH-01 fixed — now passes). | ✅ |
| 37 | 〃 | An entry with an invalid enum is rejected | U `test_invalid_enum_is_rejected`, `test_invalid_operation_completion_is_rejected`; C `…__invalid_enum__400_naming_field`. | ✅ |
| 38 | 〃 | An entry carrying a raw secret value is rejected | U `test_inline_secret_value_is_rejected`; C `…__inline_secret__400`; S `test_h_sentinel_secret_absent_from_registry_failure`. | ✅ |
| 39 | Registry changes are versioned and audited | An update creates a new version without mutating the old one | U `test_patch_writes_a_new_version`; C `…__patch_merge_patched_content_type`. | ✅ |
| 40 | 〃 | An audit record is retrievable | U `test_list_system_versions_*`; C `…__patch_merge_patched_content_type` (the versions endpoint reads back both versions). | ✅ |
| 41 | Health checks monitor registered systems | Healthy status is visible | U `test_healthy_status_is_visible`. | ✅ |
| 42 | 〃 | Unhealthy system warns but calls are still attempted | U `test_unhealthy_warns_but_calls_are_still_attempted`; I `test_health_failure_unhealthy_but_invoke_attempted`. | ✅ |
| 43 | 〃 | Health check interval change takes effect without deploy | U `test_interval_change_takes_effect_without_deploy`. | ✅ |

**Scenario notes.**
- **1, 2, 36 (was ⚠️, IH-01 — now ✅):** the API leg that carries a `secretArn` in the response was
  blocked by defect IH-01 (py-common's idempotency secret guard rejected the ARN → 500). **Fixed**
  (`490b7a4`): `assert_no_secrets` exempts well-formed AWS ARNs from the `secret=value` pattern only.
  C `…__register_with_secret_reference__201` and `…__complete_entry_with_secret_reference__readable`
  now pass (201/200 with the secret *reference*, no secret *value*).
- **20 (was ⚠️, IH-02 — now ✅):** `!`/`~~~` leaked a raw `KeyError` → 500. **Fixed** (`0f4c301`): the
  compile-boundary `except` maps every parse-time error to `InvalidMappingExpressionError` → 400.
  C `…__malformed_jsonata_expression__400_not_500[!]`/`[~~~]` now pass.
- **22 (was ⚠️, IH-01 — now ✅):** the patch API leg now passes end-to-end (IH-01 fixed); the
  no-invoke-path-cache behaviour (the actual scenario obligation) is proven by re-pointing the entry
  directly and re-invoking.
- **SSRF redirects.** The transport returns a 3xx to the classifier instead of chasing the `Location` — `classify_http_status` maps 3xx → `target-redirect` (non-retryable). Covered end-to-end by S `test_c_f03_redirect_response_classified_not_followed` (a redirect to the metadata address is not followed) and by U `test_domain.py` / `test_transports.py` (301/302 → `target-redirect`).
- **Contract conformance (Schemathesis).** The suite runs Schemathesis against all 19 operations of
  `contracts/openapi/integration-hub.yaml`; the generated conformance cases pass. The harness
  injects no bearer (the product-ordering convention), so the generated cases exercise the deployed
  401 `MissingToken` path + TMF `Error` shapes; the authenticated 2xx shapes are pinned by the
  explicit shape tests. IH-03/04/05 (query-filter validation) were contract-conformance gaps pinned
  by strict-xfail C/S tests — **fixed** (`9c20c32`), those tests now pass.

---

## Suites

> Historical (original build-group-8 run, `ece2fba`). The **regression re-test** numbers (post-fix,
> 0 xfail) are in the [regression section](#regression-re-test--defect-fixes-ih-01ih-05-buildtest-cycle-1)
> at the top of this report.

| Suite | Command | Passed | Failed | Skipped/Xfail | Duration |
|---|---|---|---|---|---|
| Contract (new, C) | `uv run --with schemathesis pytest tests/contract/test_integration_hub_contract.py -q` | 63 | 0 | 10 xfail | ~25 s |
| Contract — full dir | `uv run --with schemathesis pytest tests/contract -q` | 319 | 0 | 1 skip, 10 xfail | ~110 s |
| Security (new, S) | `uv run pytest tests/security/test_integration_hub_security.py -q` | 38 | 0 | 0 | ~0.9 s |
| Security — full dir | `uv run pytest tests/security -q` | 121 | 0 | 2 (cloud-marked) | ~14 s |
| Integration local (new, I) | `uv run pytest tests/integration/test_integration_hub_local.py -q` | 15 | 0 | 0 | ~0.8 s |
| Service unit (U, hub) | `uv run pytest services/integration-hub/tests -q` | 256 | 0 | 0 | ~10 s |
| Service unit (U, stub) | `uv run pytest services/integration-hub-stub/tests -q` | 8 | 0 | 0 | ~0.1 s |
| Coverage run (C-first order) | contract + U + S + I in one run | 372 | 0 | 10 xfail | ~48 s |

- **No flaky tests.** Every failure observed during development was a deterministic defect
  (IH-01…IH-05), reproduced from the commands below; none was intermittent.
- **The 10 xfails are the five defects** (IH-01 ×2, IH-02 ×2, IH-03 ×4, IH-04 ×1, IH-05 ×1), all
  `strict=True` — each flips to a *failure* the moment its fix lands, so the suite self-detects the
  fix and the xfail is removed on re-test.
- **Cross-module interference (board m-0200).** A *combined* `pytest tests/contract tests/security`
  run has a pre-existing authenticate-fake / Powertools-metrics-namespace interference. The new
  harness exposes `caller_injection()` and both new test modules use it as an autouse fixture; the
  per-directory verify commands above are green, and a combined run is green when the contract
  module is collected first (its harness sets `POWERTOOLS_METRICS_NAMESPACE` before `router.py`
  imports). Recorded as an observation, not a defect in this change.

---

## Coverage

`uv run pytest <contract-first order> --cov=integration_hub --cov-report=term`
→ **371 passed**, package total **86%** line coverage (threshold 80% — **met**).

| Module | Stmts | Miss | Cover |
|---|---|---|---|
| `integration_hub/__init__.py` | 0 | 0 | 100% |
| `integration_hub/config.py` | 41 | 10 | 76% |
| `integration_hub/correlation.py` | 145 | 22 | 85% |
| `integration_hub/delivery.py` | 97 | 11 | 89% |
| `integration_hub/deps.py` | 122 | 25 | 80% |
| `integration_hub/domain.py` | 62 | 0 | 100% |
| `integration_hub/health.py` | 48 | 2 | 96% |
| `integration_hub/invoke.py` | 143 | 19 | 87% |
| `integration_hub/mappings.py` | 181 | 26 | 86% |
| `integration_hub/onboarding.py` | 170 | 31 | 82% |
| `integration_hub/poll.py` | 78 | 8 | 90% |
| `integration_hub/ratelimit.py` | 42 | 2 | 95% |
| `integration_hub/receiver.py` | 125 | 22 | 82% |
| `integration_hub/registry.py` | 284 | 26 | 91% |
| `integration_hub/repository.py` | 244 | 9 | 96% |
| `integration_hub/router.py` | 348 | 52 | 85% |
| `integration_hub/ssrf.py` | 144 | 35 | 76% |
| `integration_hub/transports.py` | 149 | 49 | 67% |
| **TOTAL** | **2423** | **348** | **86%** |

The service unit suite alone measures **79%** — `router.py` sits at 53% there because the unit
tests call the per-route core functions directly, bypassing the path-dispatch + `tmf_handler`
wiring. The new contract/security/integration suites drive the real router and lift `router.py` to
**85%** and the package to **86%**. `transports.py` (67%) and `ssrf.py`/`config.py` (76%) are below
80% at module level but the package total clears the threshold; the residual misses are the
lazy-boto3 production branches in `deps.py`/`transports.py` (real-network paths exercised only
against dev — task 8.4, pending-AWS).

---

## Defects

| Id | Severity | Status | Scenario | Repro command | Expected | Observed | Suspected file | Owner |
|---|---|---|---|---|---|---|---|---|
| IH-01 | **blocker** | ✅ **fixed** (`490b7a4`) | Register a system / A complete entry is created and readable (scenarios 1, 2, 36) — any successful create/patch whose response carries a `secretArn` | `uv run --with schemathesis pytest tests/contract/test_integration_hub_contract.py -q -k register_with_secret_reference` (strict-xfail) | `POST/PATCH integrationSystem` with a `secretArn` answers **201/200** with the secret *reference* in the body (spec scenario) | `SecretLeakError` → contained **500**: py-common's `assert_no_secrets` matches the `secret:` segment of the ARN against its `secret=value` pattern | `packages/py-common/src/galaxy_common/secrets.py` (`SECRET_VALUE_PATTERNS[3]` / `assert_no_secrets`) | **backend-developer** |
| IH-02 | **major** | ✅ **fixed** (`0f4c301`) | An invalid mapping expression is rejected (scenario 20) | `uv run pytest tests/contract/test_integration_hub_contract.py -q -k malformed_jsonata` (strict-xfail); `uv run python -c "…compile_expression('!')…"` | A malformed JSONata expression is **400 InvalidMappingExpression** | The `jsonata` parser raises a raw **`KeyError`** for `!` / `~~~`; `compile_expression` catches only `JException`, so it propagates → **500** | `services/integration-hub/src/integration_hub/mappings.py` (`compile_expression` / `evaluate_expression` except clause) | **backend-developer** |
| IH-03 | minor | ✅ **fixed** (`9c20c32`) | Contract conformance — collection filters (no direct spec scenario; TMF630/contract enums) | `uv run pytest tests/contract/test_integration_hub_contract.py -q -k out_of_enum_filter` (strict-xfail) | `kind`/`mode`/`status`/`direction` out-of-enum filter → **400** | Silently accepted **200** (filter passed through unvalidated) | `services/integration-hub/src/integration_hub/router.py` (`_registry_list` / `_mapping_list`) | **backend-developer** |
| IH-04 | minor | ✅ **fixed** (`9c20c32`) | Contract conformance — `limit` maximum | `uv run pytest tests/contract/test_integration_hub_contract.py -q -k limit_above_maximum` (strict-xfail) | `limit=1001` (> contract `maximum: 1000`) → **400** | Accepted **200** (`_int_param` enforces only the minimum) | `services/integration-hub/src/integration_hub/router.py` (`_int_param`) | **backend-developer** |
| IH-05 | minor | ✅ **fixed** (`9c20c32`) | Contract conformance — mapping `systemId` filter minLength | `uv run pytest tests/contract/test_integration_hub_contract.py -q -k empty_system_id_filter` (strict-xfail) | Empty `systemId` filter (contract `minLength: 1`) → **400** | Accepted **200** | `services/integration-hub/src/integration_hub/router.py` (`_mapping_list`) | **backend-developer** |
| IH-06-obs | observation (non-blocking) | 📝 recorded | Backstop edge found while verifying IH-01 — a string that is a well-formed ARN **and** carries a `password=`/`token=` KV inside the ARN resource segment passes `assert_no_secrets` (pre-fix caught) | `uv run python -c "from galaxy_common.secrets import assert_no_secrets; assert_no_secrets({'a':'arn:aws:secretsmanager:us-east-2:123456789012:secret:password=hunter2'})"` (no raise) | — (backstop gap only) | Passes the backstop guard, but **unreachable via the API**: `_check_secret_arn` (namespace) + `_check_inline_secrets` reject it first; hub emits no events (D13) | `packages/py-common/src/galaxy_common/secrets.py` (`_ARN_RE` exemption) | **security-reviewer** (awareness) |
| IH-8.4-1 | **major** | ⛔ open | Callbacks are authenticated and correlated — *Valid callback resolves the waiting work once* (scenario 30) **from the deployed stub**; also breaks the demo's step 6 | `GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_integration_hub_dev.py -q -k signed_callback` (passes only via the test-signed substitution); direct repro: `curl -X POST <stub>/services/activations -H 'Idempotency-Key: x'` then watch the hub receiver — no `/callbacks` request ever arrives | the stub's signed callback reaches the hub receiver and completes the correlation row | the stub returns 202 but its **daemon-thread callback POST never completes** — Lambda freezes the execution environment after the response and suspends the thread; 0 `/callbacks` requests at the receiver over 24 h, the row stays `pending` | `services/integration-hub-stub/src/integration_hub_stub/handler.py` (`make_handler` daemon-thread `_deliver`) | **backend-developer** |
| IH-8.4-2 | minor | ⛔ open | Registry management — *Register a system* re-runnability (the demo's "the entry id is reused" claim) | `POST /integrationSystem` with an id that was `DELETE`d → 409 | recreating a soft-deleted id succeeds (the demo claims re-runnability) | the soft-deleted row still occupies the `hub_system` PK → `POST` hits the unique violation → **409 StateConflict** (the live read sees 404, the insert conflicts) | `services/integration-hub/src/integration_hub/registry.py` (`create_system` / `repository.insert_system`) | **backend-developer** |

### IH-01 detail (blocker)

- **The guard contradicts the library's own stated purpose.** `secrets.py`'s docstring: *"The
  library never reads or stores secret values — only Secrets Manager ARNs are referenced
  (AGENTS.md §8.5)."* But `SECRET_VALUE_PATTERNS[3]`
  (`"?(?:password|secret|token|api[_-]?key)"?\s*[:=]\s*"?[^\s",}]{6,}`) matches the
  `secret:galaxy/dev/integration-hub/registry/<id>/…` segment inside a legitimate ARN. The hub's
  create/patch response **must** carry `secretArn` (contract › `IntegrationSystem`; spec scenarios
  1/2/36), so every successful registration of an entry with auth or an HMAC callback secret
  answers **500** instead of 201/200.
- **Why the developer suites missed it.** The 256 unit tests call the service functions directly
  (`registry.create_system`), bypassing the `tmf_handler` idempotency gateway that runs
  `assert_no_secrets`. The contract harness is the first to drive the full router path.
- **Reproduce:**

  ```bash
  uv run python -c "
  from galaxy_common.secrets import assert_no_secrets
  assert_no_secrets({'secretArn': 'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/integration-hub/registry/cosmos/callback-hmac-AbCdEf'})"
  # → SecretLeakError: secret-shaped value detected in payload (fail-closed)
  ```

- **Recommended fix (owner backend-developer, py-common):** exempt AWS ARN strings from the
  `secret=value` pattern the same way `_is_url_or_path` already exempts URLs from the bare-token
  pattern (an ARN is a structural reference, not a `key=value` secret). A real secret value is not
  a well-formed `arn:aws:secretsmanager:…` string, so the exemption does not weaken the guard.
  Alternative (not recommended): the hub strips `secretArn` from the idempotency-stored body — but
  the contract requires it in the response, so the guard is the outlier.
- **Pinned by:** C `…__register_with_secret_reference__201`, C
  `…__complete_entry_with_secret_reference__readable` (both `strict=True`).

### IH-02 detail (major)

- `compile_expression` / `evaluate_expression` catch only `JException`. The pinned `jsonata`
  parser raises a raw `KeyError` for some malformed inputs (`!`, `~~~` — its symbol-table lookup
  misses). The `KeyError` is not an `InvalidMappingExpressionError`, so `create_mapping` /
  `create_mapping_version` do not map it to 400; it propagates to the handler factory and is
  contained as a TMF 500. **A user-supplied mapping expression must never produce a 500.**
- **Fix (owner backend-developer):** broaden the `except` in `compile_expression` /
  `evaluate_expression` to `except (JException, KeyError, ValueError)` (or `Exception` at the
  compile boundary) → `InvalidMappingExpressionError`.
- **Pinned by:** C `…__malformed_jsonata_expression__400_not_500[!]`, `[~~~]` (strict).

### IH-03 / IH-04 / IH-05 detail (minor)

Contract-conformance gaps: the list handlers pass `kind`/`mode`/`status`/`direction`/`systemId`
and `limit` straight to the repository without the contract's enum / `maximum` / `minLength`
validation, so out-of-contract filter values answer 200 instead of 400. No security impact (an
invalid filter matches nothing or is ignored), but it is contract drift (AGENTS.md §8.1). **Fix
(owner backend-developer):** validate the filter enums/bounds in the router list handlers before
the query. **Pinned by:** C `…__out_of_enum_filter__400[*]`, `…__limit_above_maximum__400`,
`…__empty_system_id_filter__400` (strict).

### Dependency audits (task 8.6)

- **pip-audit** (`uv run --with pip-audit pip-audit`): **No known vulnerabilities found.** The
  listed "skip reasons" are the repo's own local `galaxy-*` workspace packages (not on PyPI) —
  expected, not vulnerabilities. The new `jsonata-python` dependency is clean.
- **npm audit**: **22 vulnerabilities (1 low, 18 moderate, 3 high)**, all reached only via
  `@fission-ai/openspec@2.3.0` → `skills` → `tar` (node-tar DoS, GHSA-9239-v992-p74f) — a **dev
  tool**, not shipped runtime code. **No app workspace** (`apps/*`, `packages/ui-kit`,
  `packages/api-clients`) depends on `tar`/`skills`/`openspec`. These are **pre-existing** (the
  OpenSpec CLI is pinned per AGENTS.md §3; this change adds no npm dependencies). The only
  remediation `npm audit` offers is `npm audit fix --force`, which **downgrades openspec to 2.0.0**
  — a breaking change conflicting with the AGENTS.md §3 pin of OpenSpec **2.3.0**. **Decision: do
  not run `--force`.** Recorded with justification; recommend the factory track an openspec release
  resolving the `tar` advisories, or accept the dev-tool risk for the showcase. **Not** a defect in
  the change under test.

---

## Agent evals

**N/A — this change ships no ADK agents.** The proposal scope is the `integration-hub` component
(registry, transports, mappings, onboarding backend, the seam, the callback receiver). The
integration-onboarding agent and MCP exposure are a **later change** (proposal scope; design D13 /
TM-IH-26 carry-forward). No `agents/<agent>/evals/` sets are in scope, so there is nothing to run
or mark pending.

---

## Pending-AWS (task 8.4 — ✅ RUN against dev 2026-12-08, see the task 8.4 section above)

Task **8.4** (real-AWS checks `tests/integration/test_integration_hub_dev.py`) is now **run against the
deployed dev environment** (the `aws-toolkit` login is valid and the stacks are deployed — task 10.1). The
four real-dev checks it required are each covered by a passing test in the new suite (see the
[task 8.4 section](#task-84--real-aws-suite-against-the-deployed-dev-environment)):

1. the invoke path — DSQL IAM auth + the scoped `GetSecretValue` grant + the SSRF pinning transport to the deployed stub — ✅ leg 1;
2. the callback receiver — a real signed callback completing a real correlation row — ✅ leg 2 (test-signed substitution, defect IH-8.4-1);
3. the delivery sweeper — a fast-path delivery failure retried by the real schedule — ✅ leg 3 (test-signed substitution, defect IH-8.4-1);
4. the smoke legs — the health endpoint + one invoke round-trip against the stub target — ✅ leg 4.

The run surfaced **IH-8.4-1 (major)** — the deployed stub never delivers its signed callback on Lambda —
and **IH-8.4-2 (minor)** — a soft-deleted registry entry blocks recreation. Both are reported, not worked
around. The local suite (`tests/integration/test_integration_hub_local.py`, task 8.3) remains the same flow
against the stub handler + moto.

---

## Task disposition (build group 8, local portions)

| Task | Status | Note |
|---|---|---|
| 8.1 Contract tests (Schemathesis) | **ticked** | Suite written; Schemathesis conformance + explicit shape tests pass (63 passed). The five defects are pinned as strict-xfail proof tests, not worked around. |
| 8.2 Security tests | **ticked** | 38 new tests pass; full `tests/security` green (121 passed, 2 cloud-skipped). |
| 8.3 Integration suite (local) | **ticked** | 15 tests pass locally (stub handler + moto). The dev re-run is 8.4 (pending-AWS). |
| 8.4 Real-AWS / deploy-gated | **ticked** | Suite written + **green against dev (5/5, re-runnable)** — see the task 8.4 section. Surfaced IH-8.4-1 (major, stub callback) + IH-8.4-2 (minor, soft-delete/recreate); legs 2–3 use a documented test-signed-callback substitution until IH-8.4-1 is fixed. |
| 8.5 Traceability matrix + coverage ≥ 80% | **ticked** | 43/43 scenarios mapped; coverage 86% (≥ 80%). |
| 8.6 Dependency audits | **ticked** | pip-audit clean; npm audit characterized (pre-existing dev-tool risk, justified). |

---

## Verdict rationale

**Regression re-test (build⇄test cycle 1): PASS.**

- **All five defects IH-01…IH-05 are fixed and verified in the shipped code** (commits `490b7a4`,
  `0f4c301`, `9c20c32`); the six strict-`xfail` proof-test decorators are removed (`78ff8c5`) and the
  ten pinned cases now assert the fixed behaviour — the contract suite is **73 passed, 0 xfail**.
- **All 43 scenarios** have at least one automated test and are now **fully green** — the four
  previously defect-gated scenarios (1, 2, 20, 22/36) pass end-to-end through the API leg.
- **All suites green** (contract 329/1 skip, security 121/2 cloud, integration 15, service units 268,
  stub 8, py-common 163); **no flaky tests** (first-run green, no re-runs).
- **Coverage ≥ 80%** on the changed packages (`integration_hub` 85%, `galaxy_common.secrets` 94%).
- **Lint / types clean** on every fix-touched file (`ruff`, `mypy --strict`); the repo-wide residual
  findings are pre-existing and untouched by the fixes.
- The m-0356 risky spots are verified: the IH-01 ARN exemption does **not** weaken the guard for real
  secret values, AKIA ids, Bearer tokens or secrets smuggled next to an ARN; the IH-02 `except` is
  scoped to the compile boundary only; empty-enum → 400 matches the contract; `limit <= 1000` is
  enforced on all four list routes.
- Per the verdict rules, a PASS requires *no open blocker or major defects*. **IH-01 (blocker)** and
  **IH-02 (major)** are fixed and verified; IH-03/04/05 (minor) are fixed. The one residual is
  **IH-06-obs** — a narrow, API-unreachable backstop edge in the ARN exemption, recorded as an
  observation for security-reviewer awareness, **not** verdict-blocking.
- **Loop budget:** build⇄test cycle 1 of 3 — the fixes landed on the first cycle, so this closes the
  build⇄test loop with **PASS** (no further cycle needed).
