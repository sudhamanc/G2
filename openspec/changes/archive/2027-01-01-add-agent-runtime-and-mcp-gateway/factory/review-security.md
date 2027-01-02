# Security review — add-agent-runtime-and-mcp-gateway (post-archive merge cycle)

Mode: `code` (post-archive security re-review on the merged tree, digest `270ab2e6`).
Stage owner: security-reviewer.
Date: 2027-01-02.
Run: `cc84b036-cb32-49a6-99a4-a930e191cbd8`, attempt 1.
Checkout: `change/add-agent-runtime-and-mcp-gateway`, workspace `add-agent-runtime-and-mcp-gateway`.
Change location: `openspec/changes/archive/2027-01-01-add-agent-runtime-and-mcp-gateway`.

- Evidence digest before review: `270ab2e608d3ef4cff05a3322a3eaebbb470bb6e792da20984994cfb53c6399c`
- Evidence digest after review: `270ab2e608d3ef4cff05a3322a3eaebbb470bb6e792da20984994cfb53c6399c` (matches the assigned digest — implementation unchanged during review).
- Test receipt: `ff26502f-e4d7-42be-b2d4-aa8f794961e5:1` (post-archive revalidation receipt `8955a15b-2e1f-4355-bdd0-c6a0eeac0573:1`).
- Previous cycles: cycle 1 PASS `be17e778…`, cycle 2 PASS `d130cc71…`, cycle 3 PASS `3e575956…`, post-merge PASS `cebd2751…`, DOCKER-CMD-fix PASS `2abb00c2…` (testRun `95ed03c0-73f2-4a5c-b724-c9336b62db26:1`).

## 1. Verdict

**PASS**.

No blocker and no major finding. The change is archived and deployed; the only changes since the DOCKER-CMD-fix security review are records, the archive move, the synced capability specs, a deploy-report attribution wording correction and a one-line roadmap Capabilities edit merged from `main` at `fe19ffe1` (row 8 Capabilities adds `model-registry`). No runtime, guard, gateway, infra, IAM, audience, contract, test, workflow or Dockerfile file changed (`git diff 56b0d56f..HEAD -- agents packages infra tests .github contracts services simulators` is empty). Every security control verified in the prior cycles is intact and re-verified by fresh suites on digest `270ab2e6`; the deploy record shows the released stack enforces its unauthenticated boundaries (gateway and runtime data plane 401) with the live security legs explicitly operator-pending. All remaining findings are minor/nit advisories.

## 2. Scope of this cycle

Commits since the DOCKER-CMD-fix reviewed baseline `56b0d56f` (digest `2abb00c2`):

- `cd13b487` — deploy PASS records, deploy report and ticked deploy tasks.
- `2bf8f69f` — archive the change (`openspec/changes/<id>` to `openspec/changes/archive/2027-01-01-add-agent-runtime-and-mcp-gateway`) and sync `openspec/specs/ai-agents/spec.md` (+277 lines) and `openspec/specs/model-registry/spec.md` (+58 lines) from the archived deltas.
- `8671b480` / `fe19ffe1` — merge `main`; the one product-document change is `docs/roadmap/full-platform.md` row 8 Capabilities `ai-agents` to `ai-agents, model-registry` (Writes untouched).
- `b365fcb7` — deploy-report attribution wording correction (deleted by the supervising session, with the user approval); no product change.
- `2597de81` — post-Dockerfile-fix review PASS records.
- board messages and factory log/test-report records only.

No product file changed: `git diff 56b0d56f..HEAD` on `agents/**`, `packages/**`, `infra/**`, `tests/**`, `.github/**`, `contracts/**`, `services/**` and `simulators/**` is empty. `agents/sample-agent/Dockerfile` and `tests/test_packaging.py` are byte-identical to the DOCKER-CMD-fix cycle; the archived `threat-model.md`, `test-report.md` and spec deltas are unchanged (the archive move is a rename with no content change; the archived `test-report.md` still records the prior digest `2abb00c2`, and the reactor handoff carries the current digest `270ab2e6`).

## 3. Evidence run in this checkout (fresh, post-archive digest)

All commands ran from the checkout root; output read in full; nothing edited by this review except this report.

| Check | Command | Result |
|---|---|---|
| Security suite | `uv run pytest tests/security/test_agent_runtime_and_mcp_gateway.py -q` | **30 passed** |
| Contract suite | `uv run pytest tests/contract/test_agent_runtime_and_mcp_gateway.py -q` | **23 passed** |
| Integration suite (non-cloud) | `uv run pytest tests/integration/test_agent_runtime_and_mcp_gateway.py -q -m "not cloud"` | **39 passed, 1 deselected** |
| Combined integration + security (integration first) | `uv run pytest tests/integration/test_agent_runtime_and_mcp_gateway.py tests/security/test_agent_runtime_and_mcp_gateway.py -q` | **69 passed, 1 skipped** |
| Combined integration + security (security first) | `uv run pytest tests/security/test_agent_runtime_and_mcp_gateway.py tests/integration/test_agent_runtime_and_mcp_gateway.py -q` | **69 passed, 1 skipped** |
| Combined contract + integration + security | `uv run pytest tests/contract/test_agent_runtime_and_mcp_gateway.py tests/integration/test_agent_runtime_and_mcp_gateway.py tests/security/test_agent_runtime_and_mcp_gateway.py -q` | **92 passed, 1 skipped** |
| Agent unit suite + coverage | `uv run pytest agents/sample-agent/tests -q --cov=galaxy_sample_agent --cov-report=term` | **810 passed, 0 warnings**, **94%** total (`runtime/metrics.py` 100%, `audit.py` 100%, `permission.py` 100%, `confirmation.py` 100%, `errors.py` 100%, `prompt.py` 100%, `auth.py` 100%, `app.py` 98%, `entrypoint.py` 96%, `model.py` 92%) |
| Agent-tracing suite | `uv run --directory packages/agent-tracing pytest tests -q` | **98 passed** |
| Deterministic evals | `uv run python -m galaxy_sample_agent.evals.runner --mode deterministic --json` | exit **0**: 6 passed, 0 failed, 1 pending (`cache-ratio-live`) |
| Infra full Jest | `npm --prefix infra test -- --runInBand` | **37 suites, 876 passed** |
| pip-audit (locked agent set) | `uvx pip-audit==2.10.1 --requirement <exported agent_runtime requirements> --no-deps --disable-pip --format json` | **104 deps, 0 vulnerabilities**, exit 0 |
| npm audit (production set) | `npm audit --omit=dev --json` | **0 vulnerabilities** |
| Dockerfile unchanged since DOCKER-CMD fix | `git diff 56b0d56f..HEAD --stat -- agents/sample-agent/Dockerfile agents/sample-agent/tests/test_packaging.py` | **empty** |
| Image config re-checked | `docker image inspect galaxy-sample-agent:test-95ed03c0` | `arch=arm64 os=linux cmd=["/app/.venv/bin/python","-m","galaxy_sample_agent.runtime.app"] user=galaxy` |
| Secret-shape scan of the post-review delta | grep for private keys / `sk-…` / `AKIA…` / `aws_secret_access_key =` over `git diff 56b0d56f..HEAD --name-only` | only this report line describing the scan pattern; no credential in any changed file |
| Evidence digest (before / after) | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-agent-runtime-and-mcp-gateway` | `270ab2e6…` before and after — **match** |

## 4. What changed and why the security surface is unchanged

### 4.1 Archive move and synced specs

- The change directory moved to `openspec/changes/archive/2027-01-01-add-agent-runtime-and-mcp-gateway` with no content change to `threat-model.md`, `test-report.md`, `design.md`, `proposal.md` or the archived spec deltas.
- `openspec/specs/ai-agents/spec.md` and `openspec/specs/model-registry/spec.md` now carry the delivered requirements synced from the archived deltas. The security requirements are present and unchanged in substance: gateway allowlist exposure (`ai-agents` spec:185), the notifications target allowlist of exactly `GET /notification` (`:206`), gateway inbound auth plus forwarded calling-user token with no service-account bypass and correlation propagation (`:228`), acting-user authorization never the runtime identity and refusal of a call with no acting user (`:249`), permission + explicit confirmation + fail closed + refusal recorded before any component request (`:270`), idempotency derived from the confirmed action (`:304`), tool-error hygiene without internal detail (`:320`), credentials from the secret store in memory only and never in config/logs/traces/tool payloads/answers/errors (`:397`), and the runtime identity read-only on the model registry (`model-registry` spec:249) plus profile/binding writes admin-only (`:13`) and no credential value in records/responses/events (`:43`, `:227`). No requirement was weakened by the sync.

### 4.2 Roadmap one-line merge (fe19ffe1)

`docs/roadmap/full-platform.md` row 8 Capabilities cell gains `model-registry` (`ai-agents` to `ai-agents, model-registry`). Documentation metadata only: the Writes cell, dependencies, demo value and status are unchanged, no code or configuration is touched, and capability coverage now matches the two synced spec capabilities (`ai-agents`, `model-registry`).

### 4.3 Deploy record (archived factory/deploy-report.md)

- **9.1 PASS:** release `node scripts/release.mjs apply --target=dev` exited 0 after one supervisor-granted retry (`Released 2597de81 to dev`, shared smoke test passed); `Galaxy-dev-AgentRuntime` `CREATE_COMPLETE` with 13 changes, Baseline and PortalEvents modified in place, no deletion, replacement or standing-charge resource (`deploy-report.md:61,79,310-312`).
- **Runtime security posture as deployed:** runtime environment carries the secret **name** `galaxy/dev/agent-runtime/m2m-client-secret` and `GALAXY_TRACING_SECRET_ID=galaxy/langfuse`, no secret value, provider, base URL or model id (`:189`); `infra/cdk-outputs.dev.json` and the five outputs contain names/ids/ARNs/URLs only (`:198`); the M2M secret value was never read.
- **Boundary enforcement on the live endpoints:** `POST GatewayUrl/mcp` without Authorization returns HTTP 401 (CUSTOM_JWT authorizer active, `:205`); runtime data plane invocation without a bearer returns HTTP 401 (`:207`); the shared smoke TMF 401 probes pass.
- **9.2 live security legs are operator-pending** with documented steps (`:218-299`): VI-1/H-3 catalog read through the gateway with a user token and correlation echo, `no_acting_user` refusal with zero component requests, runtime `/ping` and chat envelope on `fast`, VI-5 permitted vs unpermitted update against the real Verified Permissions store, and A-6/H-9 gateway logging/header-persistence inspection. No smoke leg leaves the registry or catalog in an unexpected state.

### 4.4 Dockerfile / image

Unchanged since the DOCKER-CMD-fix cycle, where it was verified in code, by the 16-test packaging suite and in a running container: `CMD ["/app/.venv/bin/python","-m","galaxy_sample_agent.runtime.app"]` (no `uv`/resolution/sync at start, no `ENTRYPOINT`), `USER galaxy` (uid 10001), `EXPOSE 8080` only, build-time `uv sync --frozen --no-dev --extra agent_runtime` (no dev group), selective `COPY` excluding the sample-agent `tests/`, `evals/` and package-internal `evals/`/`testing/` seams (ADV-5 addressed), no secret env or credential-shaped file in the image, and `GET /ping` HTTP 200 `{"status":"Healthy"}`. The locally built arm64 image `galaxy-sample-agent:test-95ed03c0` still reports that exact CMD and user.

## 5. Threat-model controls still holding on digest 270ab2e6

No security-critical file changed since the DOCKER-CMD-fix PASS (section 2); fresh suites re-ran green on this digest:

- **Caller-token forwarding / no service-account bypass** — guard override and target header allowlist unchanged; security sentinel and contract tests pass (30 / 23).
- **Gateway CUSTOM_JWT** `allowedClients` = runtime client only, no `allowedAudience`, no target credential provider, `passRequestHeaders` — infra unchanged; full Jest 876 passes; live gateway returns 401 without a bearer (deploy report).
- **Guard `no_acting_user` short-circuit and logging** — unchanged; security refusal tests pass.
- **Fail-closed permission gate, confirmation store, PutItem-only audit** — unchanged; security RF-1/RF-5, confirmation and fail-closed matrix tests pass.
- **Read-only runtime M2M identity, additive model-registry audience, no hub audience, component audiences excluding the runtime client** — infra unchanged; component-identities/model-registry/agent-runtime stack tests pass within the 876.
- **Least-privilege roles** (guard basic execution only, gateway invokes the guard only, runtime three secret scopes + `IsAuthorized` + `PutItem`) — unchanged; stack tests pass; deploy confirms no secret value in outputs or environment.
- **No secrets in env/logs/traces/error bodies; metric dimensions `Agent`/`ModelProfile`/`PrimaryProfile`/`FallbackProfile` only; failure log `namespace`+`error_type` only** — runtime unchanged; token/credential sentinels and metrics tests pass; image env/source scan clean.
- **Contained-error behaviour (F2), shared locked EMF emitter (F12/F13), DOCKER-CMD/ADV-5** — unchanged; tests pass (810 unit with 0 warnings, 30 security, 39 integration).
- **Credential-free SHA-pinned CI workflow and dependency audits** — unchanged; pip-audit 104 deps / 0 vulns; `npm audit --omit=dev` 0 vulns.
- **Synced specs** carry the same security requirements (section 4.1).

## 6. Findings

### 6.1 Blocker / major

None.

### 6.2 Minor / nit (advisory, non-blocking)

| ID | Severity | Owner | Status | File:line | Finding / suggested fix |
|---|---|---|---|---|---|
| ADV-1 | minor (advisory) | agent-developer | open | `agents/sample-agent/src/galaxy_sample_agent/runtime/model.py:188-251` | `validate_provider_url` resolves and rejects blocked ranges but does not pin the validated IP (DNS-rebinding TOCTOU). Actor is platform admin; runtime is PUBLIC without VPC/metadata endpoint. Suggest pinning the validated resolved address. |
| ADV-2 | minor (advisory) | agent-developer | open | `agents/sample-agent/src/galaxy_sample_agent/runtime/model.py:350-373` | `_default_token_transport` uses urllib default redirect handling for the OAuth client-credentials exchange; LiteLLM follows redirects for `baseUrl`. Low likelihood (admin-written endpoints). Suggest disabling redirects on both transports. |
| ADV-3 | minor (advisory) | agent-developer | open | `agents/sample-agent/src/galaxy_sample_agent/runtime/errors.py:226` | `RequestEnvelope.sessionId` has `min_length=1` with no `max_length` (same as code-review F11). Suggest capping `sessionId` (128–256 chars) and rejecting oversize with 400. |
| ADV-4 | minor (advisory) | devops-engineer | open | `infra/lib/agent-runtime-stack.ts:411-419` | Runtime role trust uses `aws:SourceArn` `runtime/sample_agent*`; matches the stated design. Suggest narrowing to the exact runtime ARN when settled. |
| ADV-5 | minor (advisory) | agent-developer | **addressed** | `agents/sample-agent/Dockerfile:27-32` | Selective COPY excludes sample-agent `tests/`, `evals/`, package-internal `evals/` and `testing/`; verified absent in the built image and asserted in `test_packaging.py` (16 packaging tests pass in the 810 suite). |
| ADV-6 | minor (advisory) | agent-developer | open (board m-6190) | `agents/sample-agent/Dockerfile:28` | `COPY packages/agent-tracing/` copies the tracing member whole (its `tests/` and local caches `.coverage`/`.mypy_cache`/`.ruff_cache`); image hygiene only, synthetic placeholders only, no runtime import, private image. Suggest narrowing COPY to `pyproject.toml` + `src/` and/or a root `.dockerignore`. |

Carried code-review advisories F3–F9, F11, F14, F15 and S1 remain recorded in the archived `factory/review-code.md` with their owners; none is a security blocker. No skip, xfail or allow-list was added to any test.

No challenge or red-flag thread was raised this cycle (no blocker or major finding).

## 7. Checks that could not run in this checkout / remain operator-pending

- **Deployed live security legs (task 9.2)** — operator-pending with documented steps in the deploy report (§6): VI-1/H-3 gateway read with a user token and correlation echo, `no_acting_user` refusal with zero component requests, runtime `/ping` and chat envelope, VI-5 permitted/unpermitted update against the real Verified Permissions store, A-6/H-9 gateway header-logging inspection, and the CI first-green-run archive required-check status. The unauthorised boundaries are already verified live (gateway and runtime data plane 401; outputs and environment carry no secret value).
- **`@pytest.mark.cloud` integration test** (`test_model_registry__runtime_identity_and_gateway_tools_list_cloud`) — skipped (1 skipped in each combined run); needs an authenticated AWS session.
- **Live Langfuse secret-scan gate** — skipped (expired AWS session); offline gate unit tests and local sentinel tests pass.
- **`cache-ratio-live` eval case** — PENDING without a provider credential (deterministic runner: 6 passed, 0 failed, 1 pending, exit 0).
- **Load/soak/live latency** — not measured (deploy stage owns live measurements; the archived test report flags this missing evidence).

## 8. Conclusion

On digest `270ab2e6…` with testRun `ff26502f-e4d7-42be-b2d4-aa8f794961e5:1`, the post-archive merge changed only documentation and records: the one-line roadmap Capabilities addition (`model-registry`) and the archive/spec sync carry the same security requirements, the deploy record confirms the released stack enforces its unauthenticated boundaries with no secret in outputs or environment, and the archived Dockerfile/image remains the verified DOCKER-CMD-fix build. No security-critical implementation file changed since the previous PASS, and every suite re-ran green on this exact tree (security 30, contract 23, integration 39 + 1 cloud skip, combined 69+1 both orders and 92+1 all three, sample-agent 810 with 0 warnings at 94%, agent-tracing 98, evals 6 pass/1 pending, infra 876, clean pip-audit and npm production audit). All remaining findings are minor/nit advisories (ADV-1..ADV-4, ADV-6 open; ADV-5 addressed); the live deployed security legs and cloud/live checks are operator-pending and carry no blocking risk.

**Verdict: PASS.**
