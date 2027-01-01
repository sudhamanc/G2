# Security review — add-agent-runtime-and-mcp-gateway (post-merge cycle)

Mode: `code` (implementation security review on the merged tree, after merge
commit `8028f67c`).
Stage owner: security-reviewer.
Date: 2027-01-01.
Run: `01e7f43e-88ec-4b25-9e12-f7bb8f89481c`, attempt 1.
Checkout: `change/add-agent-runtime-and-mcp-gateway`, workspace
`add-agent-runtime-and-mcp-gateway`.

- Evidence digest before review: `cebd2751240940b97db5ecd9b585b4fef1fa644f7f45d8fe18f66eb102931af4`
- Evidence digest after review: `cebd2751240940b97db5ecd9b585b4fef1fa644f7f45d8fe18f66eb102931af4`
  (matches the assigned digest — implementation unchanged during review).
- Test receipt: `4f19fcf7-53b9-48b0-83ed-daab1909c883:1` (final merged-tree
  test report: validation receipt `fec7fd5b-ff4d-47bb-a2c6-67a02ae05a87:1`).
- Previous cycles: cycle 1 PASS `be17e778…`, cycle 2 PASS `d130cc71…`,
  cycle 3 PASS `3e575956…` (post-merge re-review follows).

## 1. Verdict

**PASS**.

No blocker and no major finding. On the merged tree (`8028f67c`, digest
`cebd2751`), every security invariant verified through cycle 3 is intact: the
merged-in `main` lines in `infra/bin/galaxy.ts` and
`infra/lib/model-registry-stack.ts` are additive (a Studio `apiEndpoint` prop
and its WebHosting wiring) and do not touch our gateway, audiences, identities,
roles or runtime; the protected agent-runtime files (gateway stack, guard,
runtime modules, `packages/agent-tracing`, CI workflow, component identities)
are byte-identical to cycle 3; the Studio security-test repair kept all 15
tests and all 236 assertions unchanged (no skip, xfail, allow-list or deleted
assertion) and only fixed the diff range and archived threat-model path; the
INFRA-1 pin fix keeps the plan-item env assertion an exact-set match; and the
integration fixture isolation changes no assertion. Fresh runs on the merged
tree are all green.

## 2. Scope of this cycle

Commits since the cycle-3 reviewed baseline `9039a8b2`:

- `8028f67c` — Merge branch `main` into `change/add-agent-runtime-and-mcp-gateway`
  (brings Studio `harden-studio-shell-and-admin`, plan-item-sites, the
  orchestration `GALAXY_HUB_PUBLISH_URL` change, seed updates, docs/tests).
- `0a4489af` — capability-routing pin update for `GALAXY_HUB_PUBLISH_URL`.
- `7d5acf5a` — merged-tree reconciliation, Studio security-test repair
  (`STUDIO-1`/`STUDIO-2`), integration fixture isolation (`ADV-AGENT-ORDER`),
  final test report.
- `e2470229` (INFRA-1 fix) and `d18e1ff4` (Studio repair) are the changes
  recorded in `factory/log.md` entries 66–69 and land in the merged working
  tree (`0a4489af` / `7d5acf5a` content).

Files changed since cycle 3 in this change's own surface:

- `infra/bin/galaxy.ts` (+1 line: `modelRegistry: modelRegistry.apiEndpoint`
  passed to `WebHostingStack`), `infra/lib/model-registry-stack.ts` (+3 lines:
  `public readonly apiEndpoint`, assigned from `modelApi.api.apiEndpoint`),
  `infra/lib/web-hosting-stack.ts` (+6 lines, Studio's `modelRegistry` API path
  and runtime config), `infra/lib/orchestration-stack.ts` (+3 lines, main's
  `GALAXY_HUB_PUBLISH_URL`), `infra/lambda/seed/**` and new merged tests/docs
  from `main` (not part of this change's Writes)
- `infra/test/capability-routing-stack.test.ts` (+1: `GALAXY_HUB_PUBLISH_URL`
  in the pinned plan-item env key list)
- `tests/security/test_studio_shell_and_admin.py` (repair: fixed Studio commit
  range, archived threat-model path — now in row 8 Writes)
- `tests/integration/test_agent_runtime_and_mcp_gateway.py` (autouse fixture
  resets the Powertools class-level metrics buffer around every test)
- `factory/*.md` (records only)

## 3. Evidence run in this checkout (fresh, merged tree)

All commands ran from the checkout root; output read in full; nothing edited by
this review except this report.

| Check | Command | Result |
|---|---|---|
| Security suite (agent-runtime) | `uv run pytest tests/security/test_agent_runtime_and_mcp_gateway.py -q` | **30 passed** (28.05 s) |
| Contract suite (agent-runtime) | `uv run pytest tests/contract/test_agent_runtime_and_mcp_gateway.py -q` | **23 passed** |
| Integration suite (agent-runtime, non-cloud) | `uv run pytest tests/integration/test_agent_runtime_and_mcp_gateway.py -q -m "not cloud"` | **39 passed, 1 deselected** |
| Combined integration + security (integration first) | `uv run pytest tests/integration/test_agent_runtime_and_mcp_gateway.py tests/security/test_agent_runtime_and_mcp_gateway.py -q` | **69 passed, 1 skipped** |
| Combined integration + security (security first) | `uv run pytest tests/security/test_agent_runtime_and_mcp_gateway.py tests/integration/test_agent_runtime_and_mcp_gateway.py -q` | **69 passed, 1 skipped** |
| Combined contract + integration + security | `uv run pytest tests/contract/test_agent_runtime_and_mcp_gateway.py tests/integration/test_agent_runtime_and_mcp_gateway.py tests/security/test_agent_runtime_and_mcp_gateway.py -q` | **92 passed, 1 skipped** |
| Studio security suite (merged, repaired) | `uv run pytest tests/security/test_studio_shell_and_admin.py -q` | **15 passed** (2 Powertools idempotency `register_lambda_context` warnings from the Studio harness — pre-existing, not a security issue) |
| Agent unit suite + coverage | `uv run pytest agents/sample-agent/tests -q --cov=galaxy_sample_agent --cov-report=term` | **809 passed, 0 warnings**, **94%** total (`runtime/metrics.py` 100%, `audit.py` 100%, `confirmation.py` 100%, `errors.py` 100%, `permission.py` 100%, `prompt.py` 100%, `auth.py` 100%, `app.py` 98%, `entrypoint.py` 96%, `model.py` 92%) |
| Agent-tracing suite | `uv run --directory packages/agent-tracing pytest tests -q` | **98 passed** |
| Deterministic eval suite | `uv run python -m galaxy_sample_agent.evals.runner --mode deterministic --json` | exit **0**: 6 passed, 0 failed, 1 pending (`cache-ratio-live`) |
| Infra full Jest (merged tree) | `npm --prefix infra test -- --runInBand` | **37 suites, 876 passed** |
| Infra typecheck | `npm --prefix infra run typecheck` | exit 0 |
| pip-audit (locked agent set) | `uvx pip-audit==2.10.1 --requirement <exported agent_runtime requirements> --no-deps --disable-pip --format json` | **104 deps, 0 vulnerabilities**, exit 0 |
| npm audit (production set) | `npm audit --omit=dev --json` | **0 vulnerabilities** |
| Protected paths unchanged since cycle 3 | `git diff 9039a8b2..HEAD --stat -- .github infra/lib/agent-runtime-stack.ts infra/lib/component-identities-stack.ts agents/sample-agent/src packages` | **empty** |
| Secret-shape scan of merged delta | grep for private keys / `sk-…` / `AKIA…` / `aws_secret_access_key =` over files changed since cycle 3 | no real credentials — the two `AKIA…` hits are synthetic test placeholders (`services/orchestration/tests/test_events.py:1739`, `tests/security/test_plan_item_sites.py:493`), plus this report's own scan-description line |
| Studio test repair fidelity | count `def test_` and `assert ` before (`8028f67c`) and after (`7d5acf5a`) repair | **15 tests / 236 assertions both before and after**; `git show 7d5acf5a` removed/added no `assert` line; no `skip`/`xfail`/allow-list markers in the file |
| Studio fixed commit range real and non-empty | `git diff --stat 896ec001..9ee9e47d` | **241 files, 30330 insertions** — the archived Studio change; `_changed_paths()` is non-empty and the scope test is not vacuous |
| Evidence digest (before / after) | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-agent-runtime-and-mcp-gateway` | `cebd2751…` before and after — **match** |

## 4. Merged-tree verification

### 4.1 Our security-critical surface is unchanged

`git diff 9039a8b2..HEAD` is empty for `agents/sample-agent/src/**`,
`packages/**`, `.github/**`, `infra/lib/agent-runtime-stack.ts`,
`infra/lib/agent-runtime/**`, `infra/lib/component-identities-stack.ts`,
`infra/lib/identity-stack.ts`, `infra/lib/product-catalog-stack.ts`,
`infra/lib/notifications-stack.ts`, `infra/lib/event-hub-stack.ts`,
`tests/security/test_agent_runtime_and_mcp_gateway.py` and the consumed
contracts. The merge added no d.ts/lockfile change in this surface.

Re-verified invariants in the merged infra:

- **Gateway `CUSTOM_JWT`** — `infra/lib/agent-runtime-stack.ts:328`
  `allowedClients: [props.agentRuntimeClientId]` only, no `allowedAudience`;
  targets carry no credential provider; interceptor `passRequestHeaders: true`
  at line 335.
- **Guard** — `agents/sample-agent/src/galaxy_sample_agent/gateway_guard/**`
  unchanged (caller-token re-validation, `Authorization` override, header
  consumption, no header/token logging).
- **Fail-closed gate / confirmation store / audit** — `permission.py`,
  `confirmation.py`, `audit.py` unchanged; audit role grant still
  `dynamodb:PutItem` only on the table ARN (`agent-runtime-stack.ts:442`), with
  the three secret scopes (`:426-429`) and `verifiedpermissions:IsAuthorized`
  on the policy-store ARN (`:435`).
- **Runtime M2M identity** — `component-identities-stack.ts` unchanged; hub
  audience still derived from `PUBLISHER_REGISTRY` only (`:495-498`).
- **Model-registry additive audience** — `infra/lib/model-registry-stack.ts:210`
  is still `${props.webClientClientId},${props.agentRuntimeClientId}`; the
  merged change to that file added only the `apiEndpoint` property
  (`:93`, `:188`) and no audience/policy edit.
- **Component audiences** — product-catalog (`product-catalog-stack.ts:436`),
  notifications (`notifications-stack.ts:584,698`) and event-hub
  (`event-hub-stack.ts:331`) still exclude the runtime client id.
- **Runtime environment** — `GALAXY_M2M_SECRET_NAME` only (`:487`), no secret
  value; gateway URL, model-registry URL, audit table env unchanged.
- **CI workflow** — `.github/workflows/agent-evals.yml` unchanged (read-only
  permissions, SHA-pinned actions, no provider/AWS credentials, pip-audit
  step); security workflow test passed in the 30-test run.
- **Metric dimensions and log extras** — unchanged since cycle 3: dimensions
  only `Agent`, `ModelProfile`, `PrimaryProfile`, `FallbackProfile`
  (`runtime/entrypoint.py:1213-1217`, `runtime/model.py:612-617`), the audit
  metric has none (`runtime/audit.py:314-316`), and the emitter failure log
  carries `metric_namespace` + `error_type` only (`runtime/metrics.py:99-106`).
- **No secrets in env/logs/traces/error bodies** — acting-user-token and
  provider-credential sentinel tests passed in the 30/39-test runs; the merged
  Studio/web-hosting lines add no secret; `bin/galaxy.ts` passes only
  `modelRegistry.apiEndpoint` (an API URL, not a credential).

### 4.2 The merged Studio lines did not loosen our guarantee

- `infra/bin/galaxy.ts` gained exactly one line since cycle 3:
  `modelRegistry: modelRegistry.apiEndpoint` in the `WebHostingStack` props
  (`infra/bin/galaxy.ts:1010`). The `ModelRegistryStack` instantiation with
  our `agentRuntimeClientId` prop (`:704`) and the `AgentRuntimeStack`
  instantiation (`:1070-1080`, with `agentRuntimeClientId` at `:1077` and the
  notifications/model-registry endpoint outputs at `:1079-1080`) are unchanged.
- `infra/lib/model-registry-stack.ts` gained `public readonly apiEndpoint` and
  its assignment only; `GALAXY_AUTH_AUDIENCE` and all policy/IAM grants are
  unchanged.
- `infra/lib/web-hosting-stack.ts` gained the same-origin Studio API path
  `/tmf-api/modelRegistryManagement/*` under the existing
  `connect-src 'self' ${props.connect.join(' ')}` CSP and
  `VITE_MODEL_REGISTRY_API_BASE_URL: '/'` — no new CSP origin, no new IAM
  role, secret or resource. The Studio security test asserts this explicitly
  (`tests/security/test_studio_shell_and_admin.py:1276-1315`).
- The orchestration `GALAXY_HUB_PUBLISH_URL` env addition from `main`
  (`infra/lib/orchestration-stack.ts:297-299`) is main's own change; the
  capability-routing pin update (`infra/test/capability-routing-stack.test.ts:676`)
  adds `GALAXY_HUB_PUBLISH_URL` to an **exact-set** `toEqual` assertion (both
  the shared plan-item key list and the orchestrator list) — strictness is
  preserved, and the full 876-test infra suite passes.

### 4.3 Studio security-test repair kept every assertion strict

Repair commit `7d5acf5a` on `tests/security/test_studio_shell_and_admin.py`
(now in row 8 Writes per the owner amendment):

- `BASELINE_REFS`/`_base_ref()` (merge-base with `main`) replaced by the Studio
  change's own fixed commit range `896ec001..9ee9e47d`
  (`:91-92`, `:415-436`); `_changed_paths`/`_added_lines` diff that range.
  Verified the range is real (241 files) and `_changed_paths()` is non-empty,
  so `test_studio_security__files__no_change_outside_declared_scope`
  (`:1338-1365`) still asserts zero changed files under the banned prefixes and
  lockfile names.
- `_added_lines` still feeds every additive-only assertion
  (`:1295-1330`): web-hosting additions must contain `modelRegistry` or
  `VITE_MODEL_REGISTRY_API_BASE_URL` and no IAM/secret/role/bucket/WAF/cert
  line; model-registry-stack additions must be `apiEndpoint` only; galaxy.ts
  additions must be `modelRegistry` only; seed additions must not create
  groups/users/secrets/user-role rows.
- Archived threat-model path fixed to
  `openspec/changes/archive/2027-01-01-harden-studio-shell-and-admin/factory/threat-model.md`
  (`:1375-1380`); the residual-record assertion itself is unchanged.
- Counted tests and assertions before and after the repair: **15 tests and 236
  assertions in both**; `git show 7d5acf5a` removed and added no `assert`
  line; the file contains no `skip`, `xfail`, `pytest.mark` or allow-list entry
  (`grep` over the file). All 15 pass on the merged tree.
- The one behaviour delta is that untracked working-tree files are no longer
  folded into `_changed_paths` (the Studio change is merged/archived, so its
  changed path set is its commit range); this does not relax any product
  security assertion and avoids false positives from the shared checkout.

### 4.4 Integration fixture isolation (`ADV-AGENT-ORDER`)

`tests/integration/test_agent_runtime_and_mcp_gateway.py:550-560` clears the
Powertools class-level `Metrics()` buffer before and after each test
(`Metrics().clear_metrics()`), because another suite running first in the same
process can leave foreign metric state in the shared buffer. The production
emitter is unaffected (it never reads that buffer) and no assertion was
changed or removed. Combined contract + integration + security now runs
**92 passed, 1 skipped**; integration + security passes in both orders.

## 5. Threat-model controls re-verified on the merged tree

- **Caller-token forwarding / no service-account bypass**, **fail-closed
  permission gate / confirmed intent**, **PutItem-only audit**,
  **confirmation store**, **guard `no_acting_user` short-circuit**,
  **read-only runtime M2M identity / additive audience / no hub audience**,
  **gateway `allowedClients` restriction**, **no secrets in logs/traces/env/
  error bodies**, **credential-free pinned CI**: all unchanged (section 4.1)
  and covered by the 30 security, 39 integration, 23 contract, 809 unit and
  876 infra tests that passed fresh on this digest.
- **Contained-error behaviour (F2)** and **shared EMF emitter (F12/F13)**:
  unchanged since cycle 3; their regression tests are inside the 30-test
  security run and the 39-test integration run that passed.
- **Merged Studio security surface** — Studio's own security invariants
  (no `dangerouslySetInnerHTML`/`eval`/`new Function`/`innerHTML`; no token in
  `localStorage`; no credential field/embedded credential; screen gate issues
  zero requests; dev proxy guard; query error mapping; role/profile/binding
  form invariants; additive infra only; declared scope; accepted residuals
  recorded; admin system-role precondition) verified by its 15 tests on the
  merged tree; nothing loosened by the repair (section 4.3).

## 6. Findings

### 6.1 Blocker / major

None. INFRA-1 (merged-tree infra pin failure, major to the test stage) is
fixed and verified by the 876-test infra run; STUDIO-1/STUDIO-2 (main-origin
Studio security test failures on the merged tree) are fixed without loosening
any assertion (15/15 pass, 236 assertions unchanged).

### 6.2 Minor / nit (advisory, non-blocking)

Carried from earlier cycles (still open; code unchanged; cycle-1 board messages
m-5985..m-5989 remain the record):

| ID | Severity | Owner | File:line | Finding | Suggested fix |
|---|---|---|---|---|---|
| ADV-1 | minor (advisory) | agent-developer | `agents/sample-agent/src/galaxy_sample_agent/runtime/model.py:188-251` | `validate_provider_url` resolves and rejects blocked ranges before the call but does not pin the validated IP (DNS-rebinding TOCTOU). Actor is platform admin (profile `baseUrl`); runtime is PUBLIC-network without VPC or metadata endpoint. | Pin the validated resolved address for the connection (or connect by validated IP preserving SNI/Host). |
| ADV-2 | minor (advisory) | agent-developer | `agents/sample-agent/src/galaxy_sample_agent/runtime/model.py:350-373` | `_default_token_transport` uses `urllib.request.urlopen` with default redirect handling for the OAuth client-credentials exchange (client secret in the form body); the LiteLLM provider client follows redirects for `baseUrl`. Low likelihood (admin-written endpoints). | Disable redirects on both transports or reject 3xx. |
| ADV-3 | minor (advisory) | agent-developer | `agents/sample-agent/src/galaxy_sample_agent/runtime/errors.py:226` | `RequestEnvelope.sessionId` has `min_length=1` with no `max_length` (same as code-review F11); it becomes a confirmation-store key, ADK session id, trace `session_id` and echoed response field. | Cap `sessionId` (128–256 characters) and reject oversize with 400. |
| ADV-4 | minor (advisory) | devops-engineer | `infra/lib/agent-runtime-stack.ts:411-419` | Runtime execution role trust uses `aws:SourceArn` `runtime/sample_agent*`; a future runtime in this account whose name starts with `sample_agent` would be trusted by the role's secret/VP/PutItem grants. Matches the stated design pattern. | Narrow to the exact runtime ARN once the runtime name is settled. |
| ADV-5 | minor (advisory) | agent-developer | `agents/sample-agent/Dockerfile:27` | The image copies the whole `agents/sample-agent/` package, including `tests/`, `evals/` and `testing/` seams. A-7 resolved by asserting the seams are inert (no production import; import-isolation tests pass) and no route reaches them; image hygiene only. | Exclude `tests/`, `evals/` and `testing/` from the image in a later change. |

No new advisory was raised by the merge. Code-review advisories F3–F9, F11 and
F14 remain recorded in `factory/review-code.md` with their owners; none is a
security blocker. Observation (not a finding): the Studio security suite emits
two Powertools idempotency `register_lambda_context` warnings from the Studio
test harness; they originate in the merged Studio tests, are unrelated to this
change's runtime and carry no security impact.

No challenge or red-flag thread was raised this cycle (no blocker or major
finding).

## 7. Checks that could not run in this checkout

Unchanged assignment residuals (AWS session expired):

- **Deployed-boundary integration test** (`@pytest.mark.cloud`,
  `test_model_registry__runtime_identity_and_gateway_tools_list_cloud`) —
  skipped (1 skipped in each combined run). Covers H-3 and VI-1 at the deployed
  boundary.
- **Live Langfuse secret-scan gate** — skipped (expired AWS session); offline
  gate unit tests and local sentinel tests pass.
- **`cache-ratio-live` eval case** — PENDING without a provider credential
  (deterministic runner: 6 passed, 0 failed, 1 pending, exit 0).
- **VI-1 deployed gateway `Authorization` override, VI-5 deployed
  `IsAuthorized` parity, H-9 gateway logging configuration** — local
  equivalents pass; deploy smoke and logging inspection are scheduled for the
  deploy stage.

## 8. Conclusion

On the merged tree at digest `cebd2751…` with testRun
`4f19fcf7-53b9-48b0-83ed-daab1909c883:1`, the change's security invariants are
intact: the merged Studio lines are additive and do not touch the gateway,
guard, runtime, identities, roles, audiences or secrets; the fixed Studio
security tests remain as strict as before the repair (15 tests, 236
assertions, no skip/xfail/allow-list); the INFRA-1 pin change keeps the
plan-item env assertion an exact-set match; the integration fixture isolation
changes no assertion; and every suite — agent-runtime security 30, contract 23,
integration 39 (+1 cloud skip), combined 92 (+1 skip), sample-agent 809 with 0
warnings at 94%, agent-tracing 98, evals 6 pass/1 pending, infra 876, Studio
security 15 — passes fresh, with both dependency audits clean and the evidence
digest unchanged before and after review. The five carried minor advisories and
the deferred deploy-stage checks carry no blocking risk.

**Verdict: PASS.**
