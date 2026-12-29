# Security review — add-capability-registry (implementation, refreshed on merged base)

> **Stage:** review-security (security-reviewer, after tests pass; re-run on the post-merge implementation).
> **Verdict: PASS** — the merged base (main at `a9f05b8b`: `3d768a93` perf, `04985684` roadmap Writes) introduces no security-relevant change to this feature's routes, auth, SQL or infra; every security invariant re-verifies in the built code and by re-running the checks; no blocker or major finding; one minor advisory **S-1** remains open (unchanged) and residual risks **R-1**/**R-2** remain accepted.
> **Implementation digest:** `2784f46d5862f77df00db4bc8d078ae967edb28e87e167a75a164256a2b5b946` (verified before **and** after this review; matches the assignment).
> **Test receipt (assigned testRun):** `02d12952-113e-447f-8628-7288b4171f96:1` (the refreshed `factory/test-report.md` records validation receipt `e08c5d04-ac9b-4b14-9acf-b3899aec3f55:1` at the same digest).
> **Checkout:** branch `change/add-capability-registry`, base revision `a9f05b8b` (post-merge; feature commit `0c3ca143` unchanged).
> **Method:** verified the two merged main commits against the feature's security surface (routes, auth, SQL, infra), then re-verified every invariant from the prior review (digest `1e3ae44b…`) in the **built code** and by re-running all checks independently in this checkout (§5). The CR-M1 fix in `packages/fulfillment-dsl` was already reviewed and is unchanged; its validator behavior was re-executed directly (§5).

---

## 1. Merged-base verification (what changed since the prior review)

The prior review covered the CR-M1 fix at digest `1e3ae44b…` on base `a56c4409`. Since then, main was merged twice (`1497de42`, `a9f05b8b`), bringing in `3d768a93` (perf: speed up build, deploy and runtime) and `04985684` (roadmap Writes). The feature commit `0c3ca143` is unchanged.

| Commit | Files | Security relevance to this feature |
|---|---|---|
| `04985684` | `docs/roadmap/*` Writes cells, two board messages | **None** — documentation/board only; no code, contract, infra or spec change. |
| `3d768a93` | 64 files: test fixtures/conftests, `infra/lib/constructs/galaxy-python-function.ts`, scripts, `services/notifications/*`, `services/product-ordering/*`, `simulators/cpq/*`, `services/integration-hub/src/integration_hub/health.py`, `tests/security/test_orchestration_security.py` | **None to this feature's security posture.** Verified per overlap below. |

**Overlap analysis for `3d768a93` (the only commit touching this feature's components):**

- **No feature source file changed.** `git show --name-only 3d768a93` filtered to the feature's modules (`router.py`, `routing.py`, `resolution.py`, `manual_tasks.py`, `hub_client.py`, `repository.py`, `reads.py`, `events.py`, `item_execution.py`, `plan_builder.py`, `policy.py`, `idempotency.py`, identity/hub/orchestration stacks, migrations) returns **zero** files. The only same-service source file is `services/integration-hub/src/integration_hub/health.py` (health sweeper), reviewed below.
- **`health.py`:** the health sweeper now runs independent outbound health checks concurrently via `ThreadPoolExecutor(max_workers=min(8, len(entries)))`, preserving entry order for the deterministic per-row updates. `check_entry` (the outbound call and its SSRF guard) is **unchanged**; the pool is bounded; no auth, routing, SQL or event surface touched. Not a feature route.
- **`infra/lib/constructs/galaxy-python-function.ts`** (shared Lambda construct, used by this feature's functions): the diff adds only a bundle-cache directory mechanism (`GALAXY_BUNDLE_CACHE_DIR` env, `.venv`/`venv` exclusion) and build parallelization. Grep of the diff for IAM/policy/role/secret/env-injection/timeout/log-retention/tracing/function-URL/authorizer/CORS/public-access changes returns **nothing** beyond the bundle-cache env. No new grant, no widened permission, no changed runtime security property.
- **Test fixtures and test-runner changes** (`conftest.py` across services, `tests/workflows/test_item_execution.py`, `tests/security/test_orchestration_security.py`, service-catalog tests): fixture parallelization and `DurableFunctionTestRunner(poll_interval=0.01)` parameters only. Grep of those diffs for weakened/removed `assert`, auth, token, JWT, principal, role, secret or denial assertions returns **nothing**. No security assertion was relaxed.
- **Other services** (`notifications`, `product-ordering`, `simulators/cpq`, `identity-access` tests): different components; no interaction with this feature's routes, auth, SQL or infra.

**Conclusion:** the merged base does not alter this feature's security posture. All prior-review invariants (§2) were re-verified against the post-merge tree.

---

## 2. Threat-model invariant re-verification (exit criteria)

| # | Invariant | Result | Evidence (file:line, post-merge tree) |
|---|---|---|---|
| 1 | Handler-side Cognito JWT required by default; TMF-shaped 401 on all new hub/orchestration routes | **PASS** | Hub: `services/integration-hub/src/integration_hub/router.py:863` (`_AUTH = auth_config()`); 27 handlers wrapped with `auth=_AUTH` (grep count). Orchestration: `manual_tasks.py:772` `_authenticate(event, config.auth_config())` before body work. Tests re-run green (§5): hub `test_capability_api.py::test_every_new_route_requires_a_valid_token`, contract `test_capability_routing__every_new_operation_requires_a_token`, orchestration `test_manual_tasks.py` missing-token 401. |
| 2 | Fail-closed Cedar: `manageCapabilityRouting`/`viewCapabilityRouting` for `integrationEngineer` **User** only; `resolveCapability` for User + named-`Client` for `orchestrationM2mClientId` only | **PASS** | `infra/lib/identity-stack.ts:299-305` (`capabilityRoutingManage`, `capabilityRoutingRead`, `resolveCapability` action declarations); schema `identity-stack.ts:1069-1090` (`resolveCapability` applies to `[User, Client]`, no Client permit in the base schema). Named-`Client` permit emitted only when `props.orchestrationM2mClientId` is set: `infra/lib/integration-hub-stack.ts:253-255`. Hub decision first in every handler (`router.py:605`). |
| 2b | `viewOrchestrationData` / `orchestrationCommand` on `ManualTask`; CPM denied; VP outage → 503 + audit | **PASS** | `identity-stack.ts` orchestration policies (orderOperations/integrationEngineer only; CPM deliberately absent); reads `manual_tasks.py` retrieve path `_authorize_view`, completion `_authorize_command`; fail-closed 403/503 with `denied`/`failed` audit via `galaxy_common/policy.py`. Tests re-run green (CPM 403, VP outage 503 in §5 suites). |
| 3 | **F-2 fix** retained: resolution `resource_id=None`; hub path ids UUID-bounded; no unvalidated caller string in Cedar/audit | **PASS** | `router.py:605` — `_authorize(_RESOLVE_ROUTING, _RESOURCE_CAPABILITY)` with no caller-supplied id before any query validation; `_bounded_resource_id` (`router.py:208`) applied at `:498,532,566,586` for item/adapter/route path ids. Unchanged by the merge. Tests: `test_capability_routing__F2_unauthorized_crafted_query_is_403_before_404`, `test_hub_F2_path_id_is_bounded_for_authorization` green in §5. |
| 4 | Principal-scoped idempotency on the three hub creates and the completion command; failure does not consume the key; replay returns the original | **PASS** | Hub creates use `IdempotencySpec(required=True)` (8 occurrences in `router.py`, grep count); completion `manual_tasks.py:728` `IdempotencySpec(required=True)`; `galaxy_common/idempotency.py:154` `build_effective_key(handler, principal, resolved_key)`. Tests re-run green (§5). |
| 5 | SSRF-free, bounded resolution client (2 s connect / 5 s read, no retry, 1 MiB bound, closed response, stack-config URL) | **PASS** | `services/orchestration/src/orchestration/hub_client.py:62-63` (`RESOLUTION_CONNECT_TIMEOUT_S = 2.0`, `RESOLUTION_READ_TIMEOUT_S = 5.0`), `:72` (`_MAX_RESPONSE_BYTES = 1024 * 1024`), `:188` rejects non-absolute/non-http(s) `GALAXY_HUB_URL`; URL comes from stack configuration, never request data (module docstring `:7`). Unchanged; `test_hub_client.py` green in §5. |
| 6 | `completionData` confined to `orchestration_plan_item.completion_data` (never logs/events/audit/step results/callback/`ManualTask` resource) | **PASS** | Writes only in `repository.py` guarded update (`:321` `completion_data = %s`, bound parameter) and the completion repository path; `events.py:93-94` documents and never reads it; `repository.py:238` notes jsonb columns never appear in predicates/indexes; the only read mapping (`repository.py:970`) is the gated job read. Tests: confinement assertions in `test_manual_tasks.py` re-run green (§5). |
| 7 | Manual-task state machine + guarded UPDATEs + partial unique index | **PASS** | Migrations `0026` (state CHECK), `0027` (partial unique open-task index) present; guarded UPDATEs with bound predicates `WHERE id = %s AND state = %s` (`repository.py:171,286,310,322`); rowcount-0 → 409/no-op. Tests green (§5). |
| 8 | Parameterized SQL only; typed columns; non-indexed jsonb; migration numbering/bundles | **PASS** | All new SQL uses `%s` bound parameters; the only f-string SQL hits are module-level constants interpolating **fixed column lists** (`repository.py:110-227`, `_SYSTEM_COLUMNS`/`_MAPPING_COLUMNS`) with `%s` value predicates — the pre-existing reviewed pattern; no caller data in any f-string SQL. No `eval`/`exec` in `routing.py`, `resolution.py`, `manual_tasks.py` (grep empty). Migration bundles: **62/62** hub+orchestration migration copies byte-identical to the bundled lambda copies (`cmp`, 0 differing; includes the 4 pre-existing hub files). |
| 9 | Outbox integrity; no hub events | **PASS** | Orchestration outbox builds with `assert_no_secrets` and inserts in the caller's transaction; publication post-commit and absorbed. New hub modules contain no outbox/event writes (unchanged by the merge). |
| 10 | No new secret, IAM grant, stack, HTTP API, Lambda, queue, schedule, table, VPC; `us-east-2`; infra tests / cdk synth nag-clean | **PASS** | Feature commit `0c3ca143` infra delta: Cedar schema/policy additions, the named-`Client` `CfnPolicy` (`integration-hub-stack.ts:253`), `GALAXY_HUB_URL` env, migrations, and tests only; **0** new `NagSuppressions`/acknowledgments (grep count). The merged perf commit's infra change is bundle-cache-only (§1). Infra Jest **4 suites / 120 passed**; `npx cdk synth --quiet` exit **0**, 0 `AwsSolutions`/Nag findings. |
| 11 | Audits and secret grep clean | **PASS** | `npm audit --omit=dev` → **found 0 vulnerabilities**; `uvx pip-audit` → **No known vulnerabilities found**; redacted secret grep over the feature commit (`git show 0c3ca143 -- 'services/*/src' 'packages/*/src' 'infra/lib'`, added lines, pattern `(api[_-]?key\|secret\|password\|token)\s*[:=]`) → **0 matches**. No credential/env files opened, no values printed. |
| 12 | F-1..F-5 verified fixed/dispositioned; residual risks R-1/R-2 recorded | **PASS** | See §3 and §4 (code paths untouched by the merge). |
| 13 | Blockers/majors posted as board threads; advisories as non-actionable messages | **PASS** (none blocking) | No blocker or major. One minor advisory **S-1** remains posted (m-3937/m-3987, non-actionable to `backend-developer`). Test-stage review requests **m-3923**, **m-3973** and **m-4232** answered in-thread (§7). |

**Auth matrix spot checks (code):** CPM has no permit for `view|manageCapabilityRouting`, `resolveCapability`, `viewOrchestrationData` or `orchestrationCommand` → 403 on every new hub route and on `GET /manualTask`, `GET /manualTask/{id}`, `POST /manualTask/{id}/completion`. Orchestration M2M client (named `Client`) gets `resolveCapability` only. Admin rides the delivered blanket. VP outage → 503 `PolicyServiceUnavailable` + `failed` audit; deny → 403 + `denied` audit.

**Side-effect-free resolution / pinned routing never re-resolved (unchanged):** `routing.resolve_capability` performs SELECTs only; the only orchestration resolve call sites are `plan_builder.py` and `commands.py` for amendment-added items; zero calls from `item_execution.py`, `coordinator.py`, `sweeper.py`, retry or rollover paths.

---

## 3. F-1..F-5 disposition (threat-model advisories, unchanged)

| ID | Disposition | Evidence (re-verified) |
|---|---|---|
| **F-1** — durable `create-manual-task` replay guard ordering | **Fixed** | `item_execution.py` reuse branch precedes the running-only skip; replay returns `created: False`, re-enters the wait, no second task/event. Tests `test_f1_create_manual_task_replay_reuses_open_task_and_resumes_timers` + integration counterpart green in §5. |
| **F-2** — unvalidated `resource_id` on resolution (hub) | **Fixed** | `router.py:605` (no resource id) + `router.py:208` bounded path ids; tests green in §5. |
| **F-3** — over-long order-context value → permanent plan-build 400 | **Fixed** | `plan_builder.py` `_context_value`/`order_context` omit empty/non-string/>256 values; tests green in §5. |
| **F-4** — completion body size check pre-parse; `assert_no_secrets` exemption note | **Fixed / documented** | `manual_tasks.py` pre-parse `Content-Length`/raw-body check; exemption recorded in LLD; tests green in §5. |
| **F-5** — idempotency response guard turns a committed completion into a contained 500 | **Accepted (fail-closed), tested** | `test_F5_secret_shaped_characteristic_after_commit_keeps_state_and_one_event` + integration counterpart green in §5. No data leak; state and single event correct. |

---

## 4. Residual risks and advisories dispositioned (S-1, R-1, R-2)

| ID | Severity / disposition | Note |
|---|---|---|
| **S-1** | **Minor — advisory, still open (code unchanged)**; owner `backend-developer` | `services/orchestration/src/orchestration/manual_tasks.py` retrieve (`raw_task_id = reads.path_id(...)` → `reads._authorize_view("ManualTask", raw_task_id)` before `uuid_or_404`) and completion (`task_id = reads.path_id(...)` → `_authorize_command("ManualTask", resource_id=task_id)`) still pass the raw `{manualTask}` path segment as Cedar `resource_id` before UUID validation. On deny/VP-error `policy.authorize` writes `target = f"{resource}:{resource_id}"` to `identity_audit_entry` and logs it, so an authenticated-but-unauthorized caller (e.g. CPM) can inject an arbitrary path string (API Gateway path limit) into the shared audit target/logs once per request. No data disclosed, no state changed; same class as fixed F-2. Re-confirmed present in the post-merge tree (§6). Remains advisory and non-blocking; posted as m-3937, refreshed as m-3987. Fix guidance unchanged: bound `resource_id` to the UUID shape (else `None`) before `authorize` on both routes, keep authorization before UUID validation (403 before 404), add a crafted/over-long path-id test asserting audit target `"ManualTask"` and no crafted value in audit/logs. |
| **R-1** | **Accepted residual risk (advisory)** | Order-supplied routing context (`vendor`, `region`, `customerId`, `productSpecificationId`) can steer adapter selection. Accepted in the threat model: resolution is deterministic, pinned and visible on the item; routing config is role-gated, versioned and audited; value-shape validation deferred to order intake/roadmap #22. No new exposure from the merge. |
| **R-2** | **Accepted residual risk (advisory)** | `orderOperations` and `integrationEngineer` are internal **global** roles: they see every order's manual tasks/characteristics and (job reads) completion data; no per-customer scoping. Accepted: CPM is denied every new route; operational role is trusted and matches delivered fallout actions. |
| R-4 / R-5 / R-7 / R-8 / R-9 | **Accepted** as in `factory/threat-model.md` §7 | Shared-cluster table isolation is application-level; completion idempotency record stores `ManualTask` incl. characteristics for 24 h principal-scoped; pre-existing `load-context` step result carries `serviceCharacteristic`; sync 400 names the caller's own capability; reads are not audited. |
| DEF-1 | **Pre-existing minor advisory (out of scope; not a security finding)** | `GET /auditRecord?actorId=` returns 200 `[]` while `AuditActorId` declares `minLength 1`. No data leak (empty list); not introduced by this change; recorded in `factory/test-report.md`. |
| Verification gap | **Operator-gated, not executed** | Approved dev deploy, live smoke (`scripts/smoke_capability_routing.py`), live API e2e (2 tests skipped with explicit reason) and p50/p95/p99 perf remain unexecuted (automatic deployment OFF; the human operator runs the dev release and smoke after this stage). Cedar semantics (validation mode OFF) are proven only by unit/contract/integration tests until the approved dev deploy runs the §10.5 smoke rows. Not a code defect; recorded honestly. |

**Threat-model mitigations verified in code:** **yes** — all invariants in §2 (1–13) and the Galaxy-specific checks (SSRF guard/no new outbound host; no new callback endpoint — HMAC/OAuth receivers unchanged; IDOR — CPM denied; prompt injection — no agents/MCP/UI in this change; secrets in step results/logs/events — completion data confined and outbox guarded; mass assignment — closed PATCH/create/completion bodies; DLQ replay/idempotency — principal-scoped keys and event dedupe) re-verified on the post-merge tree.

---

## 5. Checks run independently in this checkout (this run, numeric results)

| Check | Command | Result |
|---|---|---|
| Merged-base file scan | `git show --name-only 3d768a93` filtered to feature modules; diff greps for IAM/env/timeout/auth/assert changes | **0** feature source files; health.py bounded-pool only; infra construct bundle-cache only; no weakened assertions |
| Hub capability/routing security suites | `cd services/integration-hub && uv run pytest tests/test_capability_api.py tests/test_resolution.py tests/test_routing.py tests/test_migrations.py tests/test_router.py -q` | **302 passed**, 0 failed (20.57 s) |
| Orchestration security suites | `cd services/orchestration && uv run pytest tests/test_manual_tasks.py tests/test_hub_client.py tests/test_plan_builder.py tests/test_reads.py tests/test_events.py tests/workflows/test_item_execution.py -q` | **262 passed**, 0 failed (39.40 s) |
| Capability-routing + manual-task integration (F-1..F-5, auth matrix, zero re-resolution) | `uv run pytest tests/integration/test_capability_routing_local.py tests/integration/test_manual_task_local.py -q` | **32 passed**, 0 failed (7.22 s) |
| Fulfillment-pattern DSL (incl. CR-M1 null-target tests) | `cd packages/fulfillment-dsl && uv run pytest -q` | **199 passed**, 0 failed (1.43 s) |
| Service-catalog pattern/API suites (incl. CR-M1 save/400 tests) | `cd services/service-catalog && uv run pytest tests/test_patterns.py tests/test_api_patterns.py -q` | **117 passed**, 0 failed (1.58 s) |
| Contract sets (routing, manual task, service-catalog DSL incl. null-target pin) | `uv run --with schemathesis pytest tests/contract/test_capability_routing_contract.py tests/contract/test_manual_task_contract.py tests/contract/test_service_catalog_dsl_contract.py -q` | **62 passed**, 0 failed (24.18 s) |
| Infra Jest (Cedar, no new secret/IAM/resource, access-log format) | `cd infra && npx jest test/capability-routing-stack.test.ts test/identity-stack.test.ts test/integration-hub-stack.test.ts test/orchestration-stack.test.ts --silent` | **4 suites, 120 passed**, 0 failed (6.64 s) |
| CDK synth + cdk-nag | `cd infra && npx cdk synth --quiet -o <tmp>/cdk-out-sec-review-2` | **exit 0**; 0 `AwsSolutions`/Nag findings; 0 new suppressions |
| Dependency audit (npm) | `npm audit --omit=dev` | **found 0 vulnerabilities** |
| Dependency audit (Python) | `uvx pip-audit` | **No known vulnerabilities found** |
| Secret grep (redacted) | `git show 0c3ca143 -- 'services/*/src' 'packages/*/src' 'infra/lib'`, added lines, `(api[_-]?key\|secret\|password\|token)\s*[:=]` | **0 matches** |
| Migration bundle parity | `cmp` every `services/{integration-hub,orchestration}/migrations/*.sql` against its bundled lambda copy | **62/62 byte-identical**, 0 differing |
| CR-M1 validator behavior | `uv run --package galaxy-fulfillment-dsl python` calling `validate()`/`canonical_document()` on valid capability target, explicit `capability: null`, and `capability: null` alongside a system target | Valid target passes field validation (only omitted retry/timeout fields flagged); each null target → `InvalidStep` naming `capability` with `null` in message; `canonical_document` raises `ValidationError` on null target |
| OpenSpec validation | `npx openspec validate add-capability-registry --strict` | **valid** |
| Evidence digest before review | `evidence digest add-capability-registry` | `2784f46d5862f77df00db4bc8d078ae967edb28e87e167a75a164256a2b5b946` |
| Evidence digest after review | `evidence digest add-capability-registry` | `2784f46d5862f77df00db4bc8d078ae967edb28e87e167a75a164256a2b5b946` (unchanged) |

Notes: no test failure was observed in any suite re-run for this review. The CDK synth log contained only bundling output and the pre-existing informational notices, no nag finding. `cdk synth` wrote to a temporary output directory under the approved temp path, not into the repo.

---

## 6. Findings

### S-1 — New orchestration `manualTask` routes pass the raw `{id}` path segment as the Cedar `resource_id` (minor, advisory; unchanged, still open)

- **Severity:** minor (advisory — no data disclosure; same class as threat-model F-2, which was rated minor). Allows PASS.
- **Owner:** `backend-developer` (`services/orchestration/src/orchestration/manual_tasks.py`; `reads.py` helper).
- **Where:**
  - Retrieve route: `raw_task_id = reads.path_id(request, "manualTask"); reads._authorize_view("ManualTask", raw_task_id)` then `reads.uuid_or_404(raw_task_id)` (re-confirmed in the post-merge tree).
  - Completion route: `task_id = reads.path_id(request, "manualTask"); _authorize_command("ManualTask", resource_id=task_id)` before idempotency/validation (UUID check happens later inside the command).
  - Delivered `packages/py-common/src/galaxy_common/policy.py` writes `target = f"{resource}:{resource_id}"` into `identity_audit_entry.target` and logs it on deny/VP-error.
- **Explanation:** an authenticated but unauthorized caller (e.g. `customerProjectManager`) can call `GET /manualTask/<arbitrary path string>` or `POST /manualTask/<arbitrary path string>/completion`; `authorize` runs before UUID validation (to return 403 before 404), so on the resulting Cedar deny / VP-error an unvalidated, caller-supplied string (bounded only by the API Gateway path limit) is written into the shared `identity_audit_entry.target` and the authorization log once per request. No routing config, task data or completion data is disclosed and no state changes. Not addressed in the merge round (the merged commits touched no orchestration source); the advisory messages **m-3937**/**m-3987** to `backend-developer` remain open. No new evidence of exploitation; code unchanged since prior review.
- **Fix guidance (unchanged):** bound the value before `authorize` on both routes — e.g. compute `bounded = task_id if uuid-shaped else None` and pass `resource_id=bounded`, or pass `resource_id=None` for the read as the delivered read handlers do. Keep authorization before UUID validation so 403 still precedes 404 (Cedar policies are role-only and do not condition on the resource id). Add a unit test asserting an unauthorized caller with a crafted/over-long path id yields 403 with audit target `"ManualTask"` (no raw id) and no crafted value in the audit row or logs.
- **Disposition:** **advisory**, non-blocking; allows PASS. Re-reported in this refreshed review at the new digest; no new board thread created (m-3937/m-3987 remain the open non-actionable advisory records).

No new blocker, major or minor finding was observed; the merged base introduced no security regression.

---

## 7. Board activity

- **m-4232** (`review-request`, test-engineer → security-reviewer): re-test evidence after base merge at digest `2784f46d…` answered in-thread with this refreshed security review, the new digest/testRun and the merged-base verification.
- **m-3973** (`review-request`, test-engineer → security-reviewer): prior re-test evidence answered (m-3984); re-confirmed in-thread that the verdict stands at the refreshed digest `2784f46d…`.
- **m-3923** (`review-request`, test-engineer → security-reviewer): prior security evidence answered (m-3938/m-3986); re-confirmed in-thread that the verdict and evidence stand at the refreshed digest `2784f46d…`.
- **m-3937**/**m-3987** (non-actionable advisory messages to `backend-developer`, S-1): remain open; S-1 re-confirmed present in the post-merge tree; no new advisory thread needed.
- No blocker/major challenge or red-flag was required.

---

## 8. Verdict

**PASS.** Refreshed implementation security review at digest `2784f46d5862f77df00db4bc8d078ae967edb28e87e167a75a164256a2b5b946` with test receipt `02d12952-113e-447f-8628-7288b4171f96:1` (test-report validation receipt `e08c5d04-ac9b-4b14-9acf-b3899aec3f55:1`). The merged base (`a9f05b8b`: `3d768a93` perf, `04985684` roadmap Writes) is verified not to alter this feature's security posture: no feature source file changed; the only same-service source change is bounded health-sweeper parallelization with `check_entry` (SSRF guard) unchanged; the shared Lambda construct change is bundle-cache-only; test-fixture changes relax no security assertion. All prior invariants re-verify in the built code and by re-running the checks: handler-side JWT with TMF-shaped 401 on all new hub/orchestration routes; fail-closed Cedar (integrationEngineer `User` only for manage/view; `resolveCapability` for `User` + named-`Client` for the orchestration M2M client only; `viewOrchestrationData`/`orchestrationCommand` on `ManualTask` with CPM denied; VP outage → 503 + audit); hub F-2 fix (resolution `resource_id=None`, path ids UUID-bounded); principal-scoped idempotency on the three creates and completion; SSRF-free, bounded, closed-schema resolution client (2 s/5 s, no retry, 1 MiB, stack-config URL); `completionData` confined to `orchestration_plan_item.completion_data`; guarded manual-task state machine and partial unique index; parameterized SQL with non-indexed jsonb and byte-identical migration bundles (62/62); transactional outbox with no hub events; no new secret, IAM grant, stack, HTTP API, Lambda, queue, schedule, table or VPC, all `us-east-2`, synth nag-clean (exit 0, 0 nag findings, 0 new suppressions); audits clean and secret grep 0 matches; F-1, F-3, F-4 fixed, F-5 accepted and tested; CR-M1 null-target validation re-executed and unchanged. One minor advisory finding **S-1** remains open (orchestration manualTask raw path id as Cedar `resource_id`; audit/log pollution only, no data disclosure) and does not block; residual risks **R-1** (order-supplied routing context) and **R-2** (internal-global manual-task visibility) remain accepted and recorded. Remaining risk: operator-gated dev deploy, live smoke, live API e2e and p50/p95/p99 perf are unexecuted (automatic deployment OFF; the human operator runs the dev release and smoke after this stage), recorded as a verification gap. Digest verified identical before and after this review.
