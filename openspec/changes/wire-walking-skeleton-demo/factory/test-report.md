# Test report: wire-walking-skeleton-demo

Verdict: PASS
Validation receipt: 189c06b8-4668-460f-8fb1-4f6fec870c32:1
Implementation digest: recorded by the factory handoff of this test stage (not hard-coded here — the checkout digest moves with every implementation edit, so the accepted receipt digest is the one the handoff and the two reviews cite)
Run: 2027-01-01T08:54:28Z · e0d22fb7

> **Re-test after the D-1 fix (run `8540cd32-2893-4efc-ba01-af929b751ee4`, attempt 1).**
> D-1 (re-run HTTP request budget) was fixed in `scripts/demo-walking-skeleton.py`
> only — `_poll_until` now accepts an observation already in hand (evaluated
> first; a miss waits one interval before re-fetching) and the waits use
> cadences sized to their deadlines (jeopardy 6 s, main fallout 6 s, retry 12 s,
> completion 6 s, probe OSO 6 s, probe fallout 12 s, probe partial 3 s, hold 3 s),
> reusing the plan/PM observations the previous step already made. Re-measured
> in this checkout against the same fakes: **re-run 87 requests (was 110; budget
> ≤ 90 PASS)**, **first run 105 (was 128; ≤ 160 PASS)**, **registration 30
> (≤ 30 PASS)**. No test file was changed in that re-test, the budget assertions
> were not changed, and the script still records the same assertions: **169
> checks, all ok, 0 FAIL lines** in the default run (168 on a re-run, all ok)
> and **all 139 unique documented PASS names** from
> `docs/demo/wire-walking-skeleton-demo.md` (146 `PASS` lines) are present in
> the run (138 in the default run + the hold-mode `dead-letter message left the
> list (Studio redrive)` in the `--hold-dead-letter` test). Thread `m-5356` was
> verified and closed by its raiser (`test-engineer`) after this re-run. No new
> defect was found. Review advisories R-1 (this count, corrected from 129),
> R-2 (the budget test docstring, updated to the post-fix state) and R-6 (the
> whole-tree collection delta of `tests/conftest.py`, measured below) are
> applied in this follow-up; the only test-file change is the R-2 docstring.

## Traceability

Scenario columns: `S1`–`S17` are the 17 `studio` spec-delta scenarios
(`openspec/changes/wire-walking-skeleton-demo/specs/studio/spec.md`).
`RF1`–`RF5` are the five `## Review focus` items in `tasks.md` (each pins an
input or condition the specs leave open).

| Capability | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| studio | Order-operations dead-letter view lists and inspects dead-lettered messages | S1 Dead-letter list shows the messages of active consumers | `apps/studio/src/test/deadLetterScreen.test.tsx` › `studio__dead_letter_list__shows_active_consumers` (fields, rows, footer); `tests/e2e/walking-skeleton-demo.spec.ts` › `S1 — lists dl-1 and dl-2 …` (gated) | PASS (component); e2e gated (skipped cleanly — env unset) |
| studio | same | S2 A message whose body is not a parseable envelope shows no event type | `deadLetterScreen.test.tsx` › `studio__dead_letter_list__unparseable_body_unknown_type`; `deadLetterQueries.test.tsx` › `studio__dead_letter_format__event_type` (no `detail-type`/id fallback); e2e `S2 — …` (gated) | PASS (component); e2e gated |
| studio | same | S3 An empty dead-letter queue shows the empty state | `deadLetterScreen.test.tsx` › `studio__dead_letter_list__empty_state`; e2e `S3 — …` (gated) | PASS (component); e2e gated |
| studio | same | S4 Inspecting a message shows its body exactly as returned | `deadLetterScreen.test.tsx` › `studio__dead_letter_detail__body_as_text` (text node + markup case: no element, no link derived); `deadLetterQueries.test.tsx` › `studio__dead_letter_format__body_text`; e2e `S4 — …` and `S4 (markup) — …` (gated); RF2 | PASS (component); e2e gated |
| studio | Dead-letter view reports refusals, failures and unknown messages | S5 A listing failure renders a retryable error with its correlation id | `deadLetterScreen.test.tsx` › `studio__dead_letter_states__list_503_retry` (`corr-9`, Retry re-reads — call count 2); `deadLetterQueries.test.tsx` › `studio__dead_letter_queries__list` (503 rethrow + refetch); e2e `S5 — …` (gated) | PASS (component); e2e gated |
| studio | same | S6 A platform refusal renders as access refused | `deadLetterScreen.test.tsx` › `studio__dead_letter_states__403_access_refused` (`Forbidden`, `corr-3`, no rows; detail 403 too); e2e `S6 — …` (gated) | PASS (component); e2e gated |
| studio | same | S7 An unknown dead-letter id renders a not-found state | `deadLetterScreen.test.tsx` › `studio__dead_letter_detail__loading_and_not_found` ("S7 — a detail 404 renders dead-letter-not-found naming the id and no body"); `deadLetterQueries.test.tsx` › `studio__dead_letter_queries__detail` (404 → `data: null`); e2e `S7 — …` (gated) | PASS (component); e2e gated |
| studio | Dead-letter view is usable only by the eventOperator and admin roles | S8 A user without either role is refused with no reads | `deadLetterScreen.test.tsx` › `studio__dead_letter_gate__non_role_refused_no_reads` (names `eventOperator, admin`, zero calls); `orderOperationsSecurity.test.tsx` › `studio__security__dead_letter_role_gate`; `tests/security/test_walking_skeleton_demo.py` › `test_walking_skeleton_demo__security__role_gate_is_fail_closed_for_event_operator_and_admin`; e2e `S8/S9 — …` (gated, optional non-role creds) | PASS (component + security); e2e gated |
| studio | same | S9 An order-operations user without the eventOperator role is refused | `deadLetterScreen.test.tsx` › `studio__dead_letter_gate__order_operations_refused`; `studioShell.test.tsx` › `studio__shell__dead_letter_route` (nav hidden, route renders `AccessRefused` with zero reads); e2e `S8/S9 — …` (gated) | PASS (component); e2e gated |
| studio | Dead-letter redrive requires confirmation and is idempotent | S10 Confirmed redrive submits once with an idempotency key and removes the message | `deadLetterScreen.test.tsx` › `studio__dead_letter_redrive__confirmed_once_and_refreshed` (one POST, `Idempotency-Key`, no body, status banner, list re-read, `dl-1` gone); e2e `S10 — …` (gated) | PASS (component); e2e gated |
| studio | same | S11 Dismissing the confirmation sends no redrive | `deadLetterScreen.test.tsx` › `studio__dead_letter_redrive__dismiss_sends_nothing`; e2e `S11 — …` (gated) | PASS (component); e2e gated |
| studio | same | S12 A message already redriven elsewhere is reported as not found and refreshes | `deadLetterScreen.test.tsx` › `studio__dead_letter_redrive__404_not_found_banner_and_refresh` (refusal banner, not detail not-found; list refreshed); e2e `S12 — …` (gated); RF3 | PASS (component); e2e gated |
| studio | same | S13 A forbidden redrive leaves the message listed | `deadLetterScreen.test.tsx` › `studio__dead_letter_redrive__403_leaves_message_listed` (`Forbidden`, `corr-5`, message stays); e2e `S13 — …` (gated) | PASS (component); e2e gated |
| studio | same | S14 A duplicate confirmation redrives once | `deadLetterScreen.test.tsx` › `studio__dead_letter_redrive__same_key_resubmitted_once` (same key reused); `tests/integration/test_walking_skeleton_demo.py` › `test_walking_skeleton_demo__wsgi_harness__redrive_same_key_replays_and_different_key_404` (delivered handler: same key replays original 200, redrives once; a different key after success is 404 `NotFound`); script dead-letter leg duplicate-key assertion (`dead-letter redrive repeated with the same key replays the original 200` PASS) | PASS |
| studio | same | S15 A network failure shows an error without a correlation id | `deadLetterScreen.test.tsx` › `studio__dead_letter_redrive__network_failure_no_correlation`; e2e `S15 — …` (gated) | PASS (component); e2e gated |
| studio | Dead-letter view says when no event-hub address is configured | S16 No event-hub address shows a clear notice and no empty list | `deadLetterScreen.test.tsx` › `studio__dead_letter_notice__unconfigured_no_reads` (exact text, `role="status"`, no empty/list, zero calls); `deadLetterQueries.test.tsx` › `studio__dead_letter_queries__list` (null client → zero requests); `runtimeConfig.test.ts` › `treats an unset or empty event-hub address as not configured …`; `tests/e2e/walking-skeleton-demo.spec.ts` › `S16 — …` (gated, runtime-config empty); RF1 | PASS (component); e2e gated |
| studio | same | S17 Configuring the address replaces the notice with the list | `deadLetterScreen.test.tsx` › `studio__dead_letter_notice__configured_replaces_notice` (list and empty variants); e2e `S17 — …` and `S17 (empty) — …` (gated); RF1 | PASS (component); e2e gated |
| studio | Review focus (tasks.md § Review focus) | RF1 No event-hub address / bad proxy target | `apps/studio/src/test/deadLetterProxy.test.ts` › `studio__dead_letter_proxy__target_guard` (unset/blank → null; `https` execute-api accepted; `http:`, lookalike suffix, userinfo, path/query/hash throw) and `studio__dead_letter_proxy__vite_config` (loopback `host: '127.0.0.1'`, `secure: true`, no rewrite/configure; fail fast on invalid target); `runtimeConfig.test.ts` (`''`/`'/'`/host semantics); `deadLetterScreen.test.tsx` S16/S17; e2e S16/S17 (gated); docs hosted-notice statement (`docs/demo/…:32,168,634`; runbook); `tests/security/…::test_walking_skeleton_demo__security__vite_proxy_is_dev_only_loopback_and_target_guarded` | PASS |
| studio | Review focus | RF2 Non-parseable / HTML body | `deadLetterScreen.test.tsx` S2 and S4 markup; `orderOperationsSecurity.test.tsx` › `studio__security__dead_letter_source_assertions`; `tests/security/…::test_walking_skeleton_demo__security__studio_has_no_dangerous_html_assignment`; e2e `S4 (markup) — …` (gated) | PASS |
| studio | Review focus | RF3 Repeated redrive / race with another operator / refusal / network | `deadLetterScreen.test.tsx` S10–S15; `tests/integration/…::test_walking_skeleton_demo__wsgi_harness__redrive_same_key_replays_and_different_key_404` (duplicate key replays 200 once; new key 404 `NotFound`); `tests/security/…::test_walking_skeleton_demo__security__event_hub_redrive_requires_idempotency_key` | PASS |
| demo | Review focus | RF4 Timing drift / re-run / killed mid-way | `tests/integration/…::test_walking_skeleton_demo__budget__rerun_stays_within_90_requests` (**re-measured 87 ≤ 90 PASS** after the D-1 fix), `…__exit_codes__stage_timeout_is_1_with_last_observed_projection` (bounded wait prints the last observed projection, exit 1), `…__exit_codes__overall_timeout_is_2` (`--timeout` → exit 2), `…__restore_failure__exits_1_with_RESTORE_FAILED_and_runbook`, `…__exit_codes__assertion_failure_is_1_and_restores`, `…__registration__rerun_skips_matches_and_reuses_listener` (409 reuse, no duplicate creates), `…__hold_dead_letter__timeout_exits_1_with_last_observed_list`; runbook recovery commands (`docs/runbooks/walking-skeleton-demo.md`) | PASS (D-1 fixed and verified, thread m-5356 closed) |
| studio | Review focus | RF5 Hand-edited / hostile `?messageId=` | `deadLetterScreen.test.tsx` › `studio__dead_letter_detail__hostile_message_id` (`../x`, `a/b`, `%2F`, `a?b`, `a#b`: trimmed, only `params.path.id`, no other operation, not-found/refusal with no data); `deadLetterQueries.test.tsx` › `studio__dead_letter_queries__detail` hostile-id cases; `tests/security/…::test_walking_skeleton_demo__security__dead_letter_modules_use_only_the_generated_client` (`params.path.id` only, no interpolation/`encodeURIComponent`/template URL) | PASS |

### Demo wiring, leg 5, perf and threat-model verification (design › Test criteria; threat-model §5)

| Item | Test or check | Result |
|---|---|---|
| Act 1 order + payloads (spec → CFS → pattern, dry run before publish, rule active before order) | `tests/integration/…::test_walking_skeleton_demo__act1__call_order_and_payloads` (the fake refuses `published` without a dry run) | PASS |
| Act 1 contract shapes (spec, CFS, pattern, rule, dry run) | `tests/contract/…` (ProductSpecificationCreate, ServiceSpecificationCreate, FulfillmentPatternCreate/Step, DecompositionRuleCreate, DryRunRequest) + `galaxy_fulfillment_dsl.validate.validate` zero issues (with mutation check) | PASS |
| Registration: entries before mappings, 4 ops + 6 mappings each, callback URL read-back | `…__registration__entry_before_mapping_and_calls_bounded` (stage = 30 calls ≤ 30), contract `IntegrationSystemCreate`/`MappingCreate` ×12 | PASS |
| Registration drift (merge-patch entry, mapping version + activate, inactive activate) | `…__registration__drift_patches_entry_and_versions_mappings` | PASS |
| Idempotent re-run (409 listener reuse, no duplicate POSTs, no re-PUT config) | `…__registration__rerun_skips_matches_and_reuses_listener` | PASS |
| Request budget: first run ≤ 160; re-run ≤ 90 | **re-measured after the fix: first run 105 ≤ 160 PASS; re-run 87 ≤ 90 PASS** (was 128 / 110 → D-1, fixed and verified) | PASS |
| Request hygiene (V-2) | `…__request_hygiene__correlation_and_idempotency` (`X-Correlation-Id` fresh on every request; `Idempotency-Key` on hub registration, probe productOrder, both fallout actions, both redrives; redrive body empty + no Content-Type; PM token only on Act 4 reads) | PASS |
| CPQ submissions: main, duplicate same identity, draft refusal 400 InvalidInput, no order | `…__cpq_submissions__main_duplicate_and_refusal`; contract `draft_refusal_error_matches_tmf_error` | PASS |
| CPQ template row write/restore (V-4) | `…__cpq_template__align_restores_after_refusal_and_in_finally` (key `TEMPLATE#tpl-ott-dia-3site`/`TEMPLATE`, exact two-path SET, origin via control API, restored after refusal and in `finally`) | PASS |
| Main order: partial-failure/seed/callbackUrl null, late-callback 25 000 ms, jeopardy/fallout/retry/completion, 12 items, attempt 2, work records 4/3, milestone jeopardy | `…__main_order_leg__jeopardy_fallout_retry_and_completion`; script assertions (`jeopardy raised`, `fallout from the polling fallback`, `all 12 plan items completed`, `cosmos work-record count 4`, …) | PASS |
| Probe: rejection-after-accept, compensate → cancelled, plan `partial`, order `inProgress`, no `cancelWork` | `…__probe_leg__compensate_cancels_and_partial_plan_no_cancel_work`; contract `probeProductOrder` | PASS |
| Dead-letter leg over the delivered WSGI harness: seed, list, inspect, redrive, replay | `…__dead_letter_leg__list_inspect_redrive_over_wsgi_harness` (real `event_hub.router.handler` + FakeSqs; one send-back to the source queue) | PASS |
| Dead-letter redrive idempotency / different key 404 (V-3, S14) | `…__wsgi_harness__redrive_same_key_replays_and_different_key_404` | PASS |
| Exit codes: assertion → 1, stage timeout → 1 with last observed, overall timeout → 2, missing outputs / URL guard / sign-in / missing secret → 2 | `…__exit_codes__assertion_failure_is_1_and_restores`, `…__exit_codes__stage_timeout_is_1_with_last_observed_projection`, `…__exit_codes__overall_timeout_is_2`, `…__exit_codes__configuration_and_prerequisite_is_2[8 cases]`, `…__exit_codes__configuration_messages_are_specific`, `…__cli__invalid_run_id_timeout_and_help` | PASS |
| Restore failure → 1 with `RESTORE FAILED` + runbook command | `…__restore_failure__exits_1_with_RESTORE_FAILED_and_runbook` | PASS |
| `--hold-dead-letter` confirm / bounded timeout | `…__hold_dead_letter__operator_confirmed_redrive_exits_0`, `…__hold_dead_letter__timeout_exits_1_with_last_observed_list` | PASS |
| `--dry-run` zero network | contract `…__dry_run__exits_0_with_zero_network_and_planned_keys`, integration `…__dry_run__zero_network_calls_and_planned_keys`, security `…__dry_run_cli_makes_no_network_call` | PASS |
| V-1 URL guard | contract/`tests/security/…::test_walking_skeleton_demo__security__url_guard_refuses_unguarded_api_base` (26 cases), `…__url_guard_accepts_guarded_us_east_2_api_base`, `…__allow_url_accepts_only_loopback_https` / `…__allow_url_refuses_http_userinfo_and_non_loopback` (ADV-1 narrowing), `…__every_config_api_base_is_guarded_at_load`, `…__link_url_guard_*` | PASS |
| V-2 request hygiene | `…__request_hygiene__correlation_and_idempotency` | PASS |
| V-3 redrive idempotency | `…__wsgi_harness__redrive_same_key_replays_and_different_key_404` + component S14 | PASS |
| V-4 CPQ write/restore | `…__cpq_template__align_restores_after_refusal_and_in_finally` | PASS |
| V-5 secret redaction | integration `…__secrets__never_printed_and_redacted_in_output`, `…__safe_body__returns_only_tmf_fields_or_key_names`, `…__secrets__run_with_sentinel_never_leaks_on_failure`; security `…__no_sentinel_secret_in_stdout_stderr_or_message`, `…__safe_body_returns_only_tmf_fields_or_key_names`, `…__api_key_mirror_prints_names_never_the_value` | PASS |
| V-5 / ADV-3 (m-5309) callback-hmac describe-only, `create_secret` scoped | `…__callback_hmac_is_described_only`, `…__callback_hmac_source_never_reads_the_secret` (AST), `…__secrets__never_printed_and_redacted_in_output` (`get_secret_value` never on callback-hmac; `create_secret` only registry api-key) | PASS |
| V-6 seeded DLQ body | contract `…__seeded_event_matches_asyncapi_envelope_and_carries_no_secret`; security `…__seeded_dlq_body_carries_no_secret_shaped_value` (+ `assert_no_secrets` with planted-secret mutation); integration seeded-body assertions | PASS |
| V-7 / V-9 Studio source assertions | security `…__studio_has_no_dangerous_html_assignment`, `…__dead_letter_modules_write_no_browser_storage`, `…__dead_letter_modules_use_only_the_generated_client`, `…__dead_letter_modules_log_nothing`, `…__studio_reads_no_secret_shaped_env`, `…__fallback_poll_is_30_seconds_and_never_faster`, `…__role_gate_is_fail_closed_for_event_operator_and_admin`, `…__vite_proxy_is_dev_only_loopback_and_target_guarded`; Studio `orderOperationsSecurity.test.tsx`, `deadLetterProxy.test.ts`, `runtimeConfig.test.ts` | PASS |
| V-8 hosted notice | e2e `S16 — …` (gated, runtime-config override); component S16/S17; docs statement | PASS (component); e2e gated |
| V-10 operator-gated evidence | **pending at deploy**: live demo run (`exit 0`), local Studio dead-letter walkthrough, leg 5 + `perf`; recorded in deploy report / runbook §10 | pending |
| Playwright e2e against a running Studio | `npx playwright test tests/e2e/walking-skeleton-demo.spec.ts` → 19 skipped (gate env unset); spec skips cleanly | gated (pending operator env) |
| ADK agent evals | none — this change adds no agent, MCP tool or model profile (design › MCP and agents) | n/a |
| Contracts untouched; protected paths unchanged | `tests/security/…::test_walking_skeleton_demo__security__protected_paths_have_no_change`; `git status` clean for `contracts/`, `services/`, `packages/`, `infra/lib/`, `infra/bin/`, `docs/architecture/`, `docs/adr/`, `CHANGELOG.md`; Redocly lint valid (2 pre-existing project-management warnings) | PASS |
| Docs carry no secret value | `tests/security/…::test_walking_skeleton_demo__security__no_secret_value_in_docs_or_tests` | PASS |
| Script assertions kept by the D-1 fix | default run records **169 checks, all ok, 0 FAIL lines** (168 on a re-run, all ok); **all 139 unique documented PASS names** (146 `PASS` lines) in `docs/demo/wire-walking-skeleton-demo.md` present in the run (138 in the default run + the Studio-redrive hold-mode check in the hold test; re-measured after R-1) | PASS |

## Suites

| Suite | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|
| `uv run pytest tests/integration/test_walking_skeleton_demo.py tests/contract/test_walking_skeleton_demo.py tests/security/test_walking_skeleton_demo.py -q` (re-test, fresh) | 136 | 0 | 0 | 2.20 s |
| — contract (`tests/contract/test_walking_skeleton_demo.py`) | 14 | 0 | 0 | 0.61 s |
| — integration (`tests/integration/test_walking_skeleton_demo.py`, includes the D-1 re-run budget test) | 33 | 0 | 0 | 1.11 s |
| — security (`tests/security/test_walking_skeleton_demo.py`) | 89 | 0 | 0 | 0.43 s |
| `npm --prefix apps/studio run test` (Vitest, 20 files) | 467 | 0 | 0 | 6.86 s |
| `npm --prefix apps/studio run lint` (ESLint) | PASS | — | — | — |
| `npm --prefix apps/studio run typecheck` (`tsc --noEmit`) | PASS | — | — | — |
| `npm --prefix apps/studio run build` (`tsc` + Vite build, dist rebuilt) | PASS | — | — | 0.70 s |
| `npm --prefix apps/studio run test -- --coverage.enabled --coverage.reporter=text --coverage.include=…` | 467 | 0 | 0 | 8.98 s |
| `npx playwright test tests/e2e/walking-skeleton-demo.spec.ts` (gate env unset) | 0 | 0 | 19 | — |
| `uv run --package galaxy-agent-tracing pytest tests/security/test_secret_scan_gate.py -q` | 19 | 0 | 0 | 0.30 s |
| `npx openspec validate wire-walking-skeleton-demo --strict` | PASS ("Change 'wire-walking-skeleton-demo' is valid") | — | — | — |
| `npx --yes @redocly/cli lint` on the consumed contracts (event-hub, integration-hub, product-catalog, service-catalog, product-ordering, orchestration, project-management, service-ordering) | PASS (valid; 2 pre-existing project-management warnings accepted) | — | — | — |
| `npm audit --omit=dev` | 0 vulnerabilities | — | — | — |
| `uv run --with pip-audit pip-audit` | no known vulnerabilities (local workspace packages not on PyPI — expected) | — | — | — |
| `uv run ruff check` + `ruff format` on the new test files and `tests/conftest.py` | PASS | — | — | — |

Notes:
- `uv run pytest tests/security/test_secret_scan_gate.py -q` from the bare root
  env fails 9 cases (pre-existing: the gate needs its documented
  `uv run --package galaxy-agent-tracing` invocation; its docstring says so).
  Run as documented it is green (19 passed).
- The three pytest files share a basename. pytest's default `prepend` import
  mode raises `ImportMismatchError` when they are collected in one process, so
  the previous test stage added `tests/conftest.py` (a test-owned config file,
  40 lines) with `pytest_collectstart` / `pytest_pycollect_makemodule` /
  `pytest_collect_file` hooks that purge a stale same-basename `test_*` module
  from `sys.modules` before the next one is imported. No production code is
  affected. **Measured whole-tree collection delta (R-6): with the conftest
  1334 tests / 20 errors; without it 1031 tests / 26 errors; no test id
  collected without it is lost with it** — details and the 20 remaining
  pre-existing errors are in the section below.
- Powertools warning noise (R-8, nit): the integration suite emits 19
  `UserWarning: Couldn't determine the remaining time left. Did you call
  register_lambda_context on IdempotencyConfig?` from the delivered event-hub
  handler running under the WSGI harness. Expected in the harness context (no
  Lambda context is registered; the handler cannot read the remaining time) and
  not a failure; recorded here rather than suppressed. Pre-existing jsdom noise
  in Studio tests (`window.scrollTo`, canvas `getContext`) is unrelated.
- Coverage was measured with vitest's v8 provider
  (`@vitest/coverage-v8@3.2.7`). The provider is not in `package.json`/lock;
  it was resolved from `node_modules` only (an ephemeral install; `git status`
  for `package.json` / `apps/studio/package.json` / `package-lock.json` is
  clean). No dependency change is part of the change.
- The D-1 budget assertions are unchanged (`second_count <= 90`) and pass with
  the re-measured 87. The only test-file change in the advisory follow-up is
  the budget test docstring (R-2), updated to the post-fix expectation.

## Collection effect of `tests/conftest.py` (R-6)

Measured in this checkout with `uv run pytest tests/ --collect-only -q -p
no:cacheprovider`, once with `tests/conftest.py` present and once with the file
temporarily renamed aside in the same directory and restored afterwards (never
deleted). Test ids are the `nodeid` lines containing `::`; the sets are compared
as sets of ids, not by node counts.

| Run | Tests collected | Collection errors |
|---|---|---|
| with `tests/conftest.py` | **1334** | **20** |
| without `tests/conftest.py` (set aside, restored) | **1031** | **26** |

- **Set comparison:** every test id collected without the conftest is also
  collected with it — `ids(without) − ids(with) = ∅` (**0 ids lost**).
  With the conftest, **303 additional ids** collect: the six same-basename
  modules that otherwise raise `ImportMismatchError` now collect —
  `tests/integration/test_walking_skeleton_demo.py` (33),
  `tests/security/test_walking_skeleton_demo.py` (89),
  `tests/integration/test_user_groups.py` (8),
  `tests/security/test_user_groups.py` (17),
  `tests/integration/test_scope_order_reads_to_assigned_customers.py` (12),
  `tests/security/test_scope_order_reads_to_assigned_customers.py` (144)
  (total 303); `tests/contract/test_walking_skeleton_demo.py` (14) collects in
  both runs.
- **Mechanism:** the hook only purges same-basename `test_*` `.py` modules from
  `sys.modules` before pytest imports the next file; `conftest`, helpers and
  non-`test_` modules are never touched, and every directory keeps its own
  `__pycache__`.
- **Human decision (recorded):** keep the general purge and document it — the
  measured effect is only positive (303 more tests collect, 6 fewer collection
  errors) and later features have the same name collisions; the condition is
  met (no test id disappears).
- **The 20 remaining collection errors are pre-existing on main and outside
  this change** (follow-up, owner `devops-engineer`): `ImportError` while
  importing the test module because the root `uv` env lacks an optional test
  dependency. By missing module (all 20):
  - `fpdf` (15): `tests/contract/test_entity_audit_trail_contract.py`,
    `tests/contract/test_four_date_model_contract.py`,
    `tests/integration/test_entity_audit_trail_local.py`,
    `tests/integration/test_four_date_model_end_to_end_local.py`,
    `tests/integration/test_four_date_model_local.py`,
    `tests/integration/test_pm_assignment_local.py`,
    `tests/integration/test_pm_assignment_target_coverage.py`,
    `tests/integration/test_project_documents_local.py`,
    `tests/integration/test_project_hierarchy_dev.py`,
    `tests/security/test_entity_audit_trail_security.py`,
    `tests/security/test_four_date_model_security.py`,
    `tests/security/test_pm_assignment_gates.py`,
    `tests/security/test_pm_assignment_policy.py`,
    `tests/security/test_project_management_security.py`,
    `tests/security/test_project_reporting_security.py`;
  - `jsonata` (3): `tests/integration/test_capability_routing_local.py`,
    `tests/integration/test_integration_hub_local.py`,
    `tests/security/test_integration_hub_security.py`;
  - `aws_durable_execution_sdk_python_testing` (1):
    `tests/integration/test_manual_task_local.py`;
  - `inventory_sync` (1): `tests/security/test_inventory_sync_security.py`.

  Whole-tree collection in one process is not a configured gate
  (`tests/run_all_pytest.py` runs per-package processes); a follow-up outside
  this change should either install the optional deps in the root env or
  rename / package the colliding modules (module `__init__` or unique names)
  so collection no longer depends on the parent conftest.

## Coverage

Line coverage (Vitest v8, `--coverage.enabled`, changed `apps/studio` files;
identical to the first test run — the Studio sources did not change):

| Package / file | Lines % | Notes |
|---|---|---|
| `apps/studio/src/App.tsx` | 100 | AppInner wires `eventHubApiBaseUrl` into the client factory |
| `apps/studio/src/lib/api/clients.tsx` | 94.2 | `EVENT_HUB_TMF_BASE`, `eventHub` null when base `''`, `'/'` same-origin |
| `apps/studio/src/lib/auth/config.ts` | 100 | `eventHubApiBaseUrl = env.VITE_EVENT_HUB_API_BASE_URL ?? ''`, runtime-config override |
| `apps/studio/src/lib/roles.ts` | 83.3 | `eventOperator` + `EVENT_OPERATOR_ROLES` |
| `apps/studio/src/router.tsx` | 100 | `/operations/dead-letter` route, `validateSearch` trim/filter |
| `apps/studio/src/routes/RootLayout.tsx` | 98.9 | `Dead letter` nav link gated by `EVENT_OPERATOR_ROLES` (uncovered line 111) |
| `apps/studio/src/features/order-operations/DeadLetterScreen.tsx` | 99.7 | list/detail/redrive states (uncovered line 436) |
| `apps/studio/src/features/order-operations/deadLetterFormat.ts` | 100 | `deadLetterEventType`, `UNKNOWN_EVENT_TYPE`, `deadLetterBodyText` |
| `apps/studio/src/features/order-operations/deadLetterQueries.ts` | 88.2 | list/detail/redrive hooks, 30 s poll, invalidation (lines 116–144, 186–188) |
| `apps/studio/vite.proxy.ts` | 100 | `resolveEventHubProxyTarget` + guard |
| `apps/studio/vite.config.ts` | n/a | config file, excluded from v8 instrumentation by vitest defaults; exercised at import by `deadLetterProxy.test.ts` (13 tests: unset/blank, valid target, http, another host, lookalike, userinfo, path/query, fail-fast config load) |
| apps/studio changed files aggregate | 94.6 | all changed files ≥ 80 % lines |

Package-level check: the changed `apps/studio` files are all ≥ 80 % lines
(min 83.3 % `roles.ts`, 88.2 % `deadLetterQueries.ts`); the Studio suite overall
is 91.7 % lines. Script paths covered by the integration fakes: preflight,
`load_outputs`/`load_config`/`_guarded_api_url`/`_guarded_link_url`,
`ensure_registry` (secrets, entry, mappings, callback URL, resets, CPQ target),
`ensure_hub_listener` (201 and 409 reuse), `align_cpq_template`, `act1_catalog`,
`act2_intake`, `act3_main_order`, `act4_projections`, `probe_compensation`,
`dead_letter_leg` (API + hold modes), `restore_all`, `build_dry_run_document`,
`main` (0/1/2) — including the re-test of `_poll_until` with an in-hand
`initial` observation and the per-wait cadences (all waits still settle inside
their deadlines; see Operational evidence). Residual risk (not covered):
`http_request` (stdlib urllib), `AwsAdapter` (lazy boto3), `sign_in` via
`cognito_auth` and the real managed API response bodies — those are
operator-gated live evidence at deploy.

## Operational evidence

This change adds no runtime component or AWS resource; it adds one demo
harness, a Studio view and a dev proxy. Measured evidence against the in-process
fakes / delivered event-hub WSGI harness (deterministic fake clock, no sleeps):

- **Demo request budget (re-measured after the D-1 fix):** first run = **105**
  HTTP requests (≤ 160 PASS); registration stage = **30** calls (≤ 30 PASS);
  re-run = **87** requests (≤ 90 PASS; was 110 before the fix). The fix removed
  duplicate reads (an observation already in hand is evaluated before the first
  refetch) and used deadline-sized cadences (jeopardy 6 s, main fallout 6 s,
  retry 12 s, completion 6 s, probe OSO 6 s, probe fallout 12 s, probe partial
  3 s; hold/list unchanged 3 s); re-run breakdown after the fix: 10
  `GET processFlow/{id}`, 3 `GET falloutTask`, 1 `GET orderStatus`, 1
  `GET customerProject` (plus the CRUD/callback/redrive calls). The script's
  own assertion count is unchanged (169 checks, all ok, 0 FAIL lines in the
  default run; 168 checks all ok on the re-run; all 139 unique documented PASS
  names present — 138 in the default run + the hold-mode name).
- **Leg timings in the run (fake clock):** simulated run span **69 s**
  (≤ 5 min target); jeopardy observed **18 s** after the waiting start
  (≤ 20 s); fallout task readable **24 s** (≤ 60 s); retried item completed
  **12 s** after the retry action (≤ 90 s); plan/order completion **12 s**
  after the retry observation (≤ 60 s); probe plan `partial` **3 s** after the
  compensate action (≤ 30 s). All pinned deadlines hold with the new cadences.
- **Dead-letter redrive idempotency (delivered handler):** seed one DLQ message
  → list contains it (`approximateReceiveCount` 2) → `POST /redrive` with key
  `k-redrive-1` → 200 `RedriveResult` → same key replays the identical 200 and
  the fake SQS records exactly one send-back to `galaxy-eventhub-walking-skeleton-demo` →
  a different key (`k-redrive-2`) after success → 404 `NotFound`
  (`Dead-lettered message not found`), nothing touched → redrive without
  `Idempotency-Key` → 400 `MissingIdempotencyKey`.
- **Unauthorized / invalid requests:** URL guard refuses 26 unguarded bases
  (`http`, other region, lookalike, private/loopback/link-local/metadata,
  userinfo, empty/non-string) with exit-2 class `DemoBlocked`; `--allow-url`
  accepts only `https` loopback and still refuses `http`, userinfo and every
  non-loopback host (ADV-1 m-5307); Studio view issues **zero** requests on a
  role-gate miss and when unconfigured; a 403 renders `AccessRefused` with no
  data; a 404 detail renders not-found with no body.
- **Timeouts and bounded waits:** overall `--timeout 5` → exit 2 (`BLOCKED —
  overall --timeout exceeded`); stage wait that never settles → exit 1
  (`timed out after 60s; last observed …`, ids/states only); `--hold-dead-letter
  --hold-timeout 15` → exit 1 with the last observed list, no redrive POST. All
  polling is bounded (no retry loops beyond the scripted cadences).
- **Duplicate delivery / late callback:** modelled by the fake projection
  (OSO `late-callback` completes via the poll at ≈ 23 s after the `PT18S`
  jeopardy raise; the retry re-invokes cosmos happy-path and completes on
  attempt 2); the delivered redrive replay and the script's same-key replay
  assert "redrives once".
- **Recovery:** `finally` restores simulators, callback URLs and the CPQ
  template row on success, assertion failure, stage timeout and hold timeout;
  a failed restore exits 1 with `RESTORE FAILED — … (runbook: …)` even when
  every assertion held.
- **Studio view budgets:** 1 list request per load/retry/refresh, 0 redrive
  requests on dismiss, 0 requests when unconfigured or role-refused, poll
  interval `FALLBACK_POLL_MS = 30_000` (asserted `=== 30_000` and `>= 30_000`),
  redrive 1 request per confirmation with `Idempotency-Key` and no body — all
  asserted by the component tests above.
- **Exclusions / missing evidence (operator-gated, not claimed):** the live dev
  demo run (`scripts/demo-walking-skeleton.py` exit 0), the local Studio
  walkthrough through the Vite dev proxy, the Playwright mocked runs against a
  running Studio (gate env unset here), and leg 5 + `perf` of
  `scripts/smoke_capability_routing.py --legs 5,perf` (p50/p95/p99). Recorded
  as pending at deploy.

## Defects

No open defect. **D-1 was fixed and verified in the re-test (thread `m-5356`,
raised by `test-engineer`, fixed by `devops-engineer`, verified and closed by
`test-engineer`).**

| Id | Severity | Scenario | Repro command | Expected | Observed (before fix) | Suspected file | Root-cause hypothesis | Owner | Status |
|---|---|---|---|---|---|---|---|---|---|
| D-1 | major | Budget — demo re-run ≤ 90 HTTP requests (design › NFRs › Demo request budget; `tasks.md` Global constraints "Budgets (asserted)"; Review focus RF4) | `uv run pytest tests/integration/test_walking_skeleton_demo.py::test_walking_skeleton_demo__budget__rerun_stays_within_90_requests -q` | A second run of the script makes ≤ 90 HTTP requests (first run ≤ 160, registration ≤ 30) | Re-run made **110** HTTP requests (22 `GET processFlow/{id}`, 12 `GET falloutTask`, …); first run 128; registration 30 | `scripts/demo-walking-skeleton.py` (`_poll_until` re-read every projection immediately even when an observation was already in hand and used one 3 s cadence for every wait) | Polling volume set the count; fixed by evaluating an in-hand `initial` observation first and per-wait deadline-sized cadences (jeopardy 6 s, main fallout 6 s, retry 12 s, completion 6 s, probe OSO 6 s, probe fallout 12 s, probe partial 3 s, hold 3 s) and reusing the plan/project observations already read | `devops-engineer` | **FIXED — re-measured 87 ≤ 90; first run 105 ≤ 160; registration 30 ≤ 30; assertion unchanged and passing; m-5356 verified + closed** |
