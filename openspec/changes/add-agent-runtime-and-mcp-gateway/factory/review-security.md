# Security review — add-agent-runtime-and-mcp-gateway (DOCKER-CMD fix cycle)

Mode: `code` (implementation security review after the DOCKER-CMD / DEP-1 fix,
on digest `2abb00c2`).
Stage owner: security-reviewer.
Date: 2027-01-01.
Run: `2798ba16-1d5b-4ba7-ae75-6ec0a5836e67`, attempt 1.
Checkout: `change/add-agent-runtime-and-mcp-gateway`, workspace
`add-agent-runtime-and-mcp-gateway`.

- Evidence digest before review: `2abb00c2ce724fa317fc97c24480b3fdf363bb0e0f641e4580dcd992cea58619`
- Evidence digest after review: `2abb00c2ce724fa317fc97c24480b3fdf363bb0e0f641e4580dcd992cea58619`
  (matches the assigned digest — implementation unchanged during review).
- Test receipt: `95ed03c0-73f2-4a5c-b724-c9336b62db26:1` (test report
  validation receipt `fec7fd5b-ff4d-47bb-a2c6-67a02ae05a87:1`).
- Previous cycles: cycle 1 PASS `be17e778…`, cycle 2 PASS `d130cc71…`,
  cycle 3 PASS `3e575956…`, post-merge PASS `cebd2751…`.

## 1. Verdict

**PASS**.

No blocker and no major finding. The DOCKER-CMD / DEP-1 fix is verified in code,
by a new regression test and by direct inspection of the built image and a
running container: the image starts `/app/.venv/bin/python` directly (no `uv`
invocation, no dependency resolution or sync at start, no `ENTRYPOINT`), runs as
uid 10001, exposes only port 8080, carries only the base + `agent_runtime`
dependency set (no dev group), and its selective `COPY` removes the
sample-agent `tests/`, `evals/` and package-internal `evals/`/`testing/` seams
from the image (ADV-5 addressed). No new secret or credential surface was
introduced. All threat-model controls verified in the prior cycles hold on
digest `2abb00c2`: the only implementation change since the post-merge cycle is
`agents/sample-agent/Dockerfile` and its packaging test. One new minor advisory
(ADV-6, image hygiene) is recorded; ADV-1..ADV-4 remain open and non-blocking.

## 2. Scope of this cycle

Commits since the post-merge reviewed baseline `7d5acf5a` (digest `cebd2751`):

- `bc5bf8bd` — records the post-merge review PASS (docs only).
- `cbd5cb23` (fix run 88777cce) — `agents/sample-agent/Dockerfile` (DOCKER-CMD
  + selective COPY), `agents/sample-agent/tests/test_packaging.py` (regression
  and image-hygiene assertions).
- `56b0d56f` — `factory/test-report.md` (post-fix run and image/ping evidence).

`git diff 7d5acf5a..HEAD` on `agents/sample-agent/src/**`, `packages/**`,
`infra/**`, `tests/**`, `.github/**` is empty: no runtime, guard, gateway,
stack, IAM, audience, contract, workflow or dependency manifest changed. The
only non-record files changed are the Dockerfile and its test.

## 3. Evidence run in this checkout (fresh, DOCKER-CMD digest)

All commands ran from the checkout root; output read in full; nothing edited by
this review except this report.

| Check | Command | Result |
|---|---|---|
| Packaging tests | `uv run pytest agents/sample-agent/tests/test_packaging.py -q` | **16 passed** |
| Agent unit suite + coverage | `uv run pytest agents/sample-agent/tests -q --cov=galaxy_sample_agent --cov-report=term` | **810 passed, 0 warnings**, **94%** total (`runtime/metrics.py` 100%, `audit.py` 100%, `permission.py` 100%, `prompt.py` 100%, `confirmation.py` 100%, `errors.py` 100%, `auth.py` 100%) |
| Security suite | `uv run pytest tests/security/test_agent_runtime_and_mcp_gateway.py -q` | **30 passed** |
| Contract suite | `uv run pytest tests/contract/test_agent_runtime_and_mcp_gateway.py -q` | **23 passed** |
| Integration suite (non-cloud) | `uv run pytest tests/integration/test_agent_runtime_and_mcp_gateway.py -q -m "not cloud"` | **39 passed, 1 deselected** |
| Combined integration + security (integration first) | `uv run pytest tests/integration/test_agent_runtime_and_mcp_gateway.py tests/security/test_agent_runtime_and_mcp_gateway.py -q` | **69 passed, 1 skipped** |
| Combined integration + security (security first) | `uv run pytest tests/security/test_agent_runtime_and_mcp_gateway.py tests/integration/test_agent_runtime_and_mcp_gateway.py -q` | **69 passed, 1 skipped** |
| Combined contract + integration + security | `uv run pytest tests/contract/test_agent_runtime_and_mcp_gateway.py tests/integration/test_agent_runtime_and_mcp_gateway.py tests/security/test_agent_runtime_and_mcp_gateway.py -q` | **92 passed, 1 skipped** |
| Agent-tracing suite | `uv run --directory packages/agent-tracing pytest tests -q` | **98 passed** |
| Deterministic evals | `uv run python -m galaxy_sample_agent.evals.runner --mode deterministic --json` | exit **0**: 6 passed, 0 failed, 1 pending (`cache-ratio-live`) |
| Infra stack tests (change stacks + capability routing) | `npm --prefix infra test -- --runInBand test/agent-runtime-stack.test.ts test/model-registry-stack.test.ts test/component-identities-stack.test.ts test/capability-routing-stack.test.ts` | **4 suites, 109 passed** |
| pip-audit (locked agent set) | `uvx pip-audit==2.10.1 --requirement <exported agent_runtime requirements> --no-deps --disable-pip --format json` | **104 deps, 0 vulnerabilities**, exit 0 |
| npm audit (production set) | `npm audit --omit=dev --json` | **0 vulnerabilities** |
| Secret-shape scan of changed files | grep `agents/sample-agent/Dockerfile`, `test_packaging.py` for private keys / `sk-…` / `AKIA…` / `aws_secret_access_key =` | **no hits** |
| Image inspection | `docker image inspect galaxy-sample-agent:test-95ed03c0`; `docker run --rm --entrypoint id/ls/sh …` | **arm64/linux, cmd `["/app/.venv/bin/python","-m","galaxy_sample_agent.runtime.app"]`, user `galaxy` (uid 10001), `entrypoint=null`, `exposed={"8080/tcp":{}}`, no secret env** |
| Container `GET /ping` | `docker run -d --rm --name galaxy-agent-sec-review -p 127.0.0.1:18082:8080 galaxy-sample-agent:test-95ed03c0` then urllib `GET /ping`, then `docker stop` | **HTTP 200 `{"status":"Healthy"}`** with an `X-Correlation-Id` response header; container stopped, none left behind |
| Evidence digest (before / after) | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-agent-runtime-and-mcp-gateway` | `2abb00c2…` before and after — **match** |

## 4. DOCKER-CMD / DEP-1 and image verification

### 4.1 Start command (DOCKER-CMD, DEP-1 fixed)

- `agents/sample-agent/Dockerfile:45` `CMD ["/app/.venv/bin/python","-m","galaxy_sample_agent.runtime.app"]` — the already-installed virtual environment interpreter, matching `UV_PROJECT_ENVIRONMENT=/app/.venv` (line 14). No `uv`, `uvx`, `run`, `sync`, `lock`, `pip`, `poetry` or `pdm` token at run time; no `ENTRYPOINT` prefix (image inspect: `entrypoint=null`). The only dependency operation is the build-time `uv sync --frozen --no-dev --extra agent_runtime --package galaxy-sample-agent` (line 38).
- Regression test `agents/sample-agent/tests/test_packaging.py:238-270` (`test_packaging__container_cmd_does_not_resolve_or_sync_at_runtime`) asserts the exact CMD, reject-lists the resolution tokens, asserts no `ENTRYPOINT` and `UV_PROJECT_ENVIRONMENT=/app/.venv`; the Dockerfile contract test (`:171-236`) still asserts the build contract. 16 packaging tests pass in the 810-test suite.
- Verified running: the locally built `linux/arm64` image `galaxy-sample-agent:test-95ed03c0` has cmd `["/app/.venv/bin/python","-m","galaxy_sample_agent.runtime.app"]`; a container started from it answered `GET /ping` HTTP 200 `{"status":"Healthy"}` (with the correlation header) and was stopped cleanly. No `uv`/network resolution occurred at start.

### 4.2 Image contents: dependency set, user, exposure, no secrets

- **User/permissions:** `USER galaxy` (uid 10001, gid 10001) already set before the `uv sync` build step and used for the container; verified with `docker run --rm --entrypoint id` → `uid=10001(galaxy)`.
- **Exposure:** `EXPOSE 8080` (image `ExposedPorts` only `8080/tcp`); the app serves only `POST /invocations` and `GET /ping` (unchanged `runtime/app.py`, FastAPI docs/openapi disabled). No ENTRYPOINT.
- **Dependency set:** image venv contains `google.adk`, `litellm`, `mcp` (the `agent_runtime` extra) and does **not** contain `pytest`, `ruff` or `mypy` (`/app/.venv/bin/python -c "importlib.util.find_spec(...)"` → `pytest False, ruff False, mypy False, google.adk True, litellm True, mcp True`) — no dev group. Build command unchanged (`--no-dev --extra agent_runtime`).
- **ADV-5 addressed — selective COPY:** `Dockerfile:27-32` copies only the root `pyproject.toml`/`uv.lock`, `packages/agent-tracing/`, `agents/sample-agent/pyproject.toml`, top-level `src/galaxy_sample_agent/*.py` (`__init__.py`, `auth.py`), `runtime/` and `gateway_guard/`. In the image, `/app/agents/sample-agent` holds only `pyproject.toml` and `src/`; `tests/`, `evals/`, `src/galaxy_sample_agent/evals/` and `src/galaxy_sample_agent/testing/` are all **absent** (verified in-container). `runtime/` and `gateway_guard/` contain all production modules. Production code does not import the excluded packages (grep of `runtime/`, `gateway_guard/`, `auth.py` for `galaxy_sample_agent.evals`/`.testing` imports: only a docstring mention in `gateway_guard/__init__.py`; the import-isolation test `test_packaging__no_production_module_imports_testing` passes).
- **No secret or credential surface:** no `ARG`/`ENV` secret and no secret-bearing file added; image `Config.Env` is only the base Python/uv/`PYTHON*` values (`PATH`, `GPG_KEY` from the base image, `PYTHON_VERSION`, `PYTHON_SHA256`, `UV_TOOL_BIN_DIR`, `PYTHONDONTWRITEBYTECODE`, `PYTHONUNBUFFERED`, `UV_COMPILE_BYTECODE`, `UV_LINK_MODE`, `UV_PROJECT_ENVIRONMENT`) — no `GALAXY_*`, AWS or Langfuse values (those are supplied by the AgentCore runtime at run time). In-container scan of `/app/agents/sample-agent/src` and `/app/packages/agent-tracing/src` (outside `.venv`) found no credential-shaped string; the only `credentials`-named file is `packages/agent-tracing/tests/test_credentials.py` with synthetic placeholders (`pk-lf-test-public-0000` / `sk-lf-test-secret-0000`). No `.env`, `*.pem` or `*.key` file.
- **No runtime download/install:** no `pip install`, `uv add`, `curl`/`wget` in the Dockerfile; the image is built by CDK `AgentRuntimeArtifact.fromAsset` (platform `LINUX_ARM64`), run from the ECR bootstrap repository. `setup_tracing` (delivered foundation) still runs at first request, not at container start; it is the documented fail-open behaviour and unchanged by this cycle.

### 4.3 New minor advisory from image inspection (ADV-6)

`Dockerfile:28` still copies `packages/agent-tracing/` **whole**, so the
tracing member's `tests/` (including `test_credentials.py` with synthetic
placeholders) and local build caches (`.coverage`, `.mypy_cache`,
`.ruff_cache`) are in the image (observed in the local image and in the
CDK-staged build context `infra/cdk.out/asset.7445…` because the stack's
`exclude` patterns are root-anchored in Docker ignore mode, so nested `tests`/
`evals`/caches are not filtered). This is image hygiene only: no real secrets
(placeholders are synthetic), no runtime import, no route, private ECR image.
Suggested fix: narrow the COPY to `packages/agent-tracing/pyproject.toml` and
`packages/agent-tracing/src/` (its pyproject has no `readme` field) and/or add a
root `.dockerignore` covering `**/tests`, `**/.coverage`, `**/.mypy_cache`,
`**/.ruff_cache`, `**/__pycache__`, `**/.pytest_cache`. Owner: agent-developer
(devops-engineer for the asset exclude patterns if kept). Recorded as ADV-6,
minor advisory, non-blocking; posted to the board.

## 5. Threat-model controls still holding on digest 2abb00c2

No security-critical implementation file changed since the post-merge cycle
(section 2), and the relevant suites re-ran green on this digest:

- **Gateway `CUSTOM_JWT`** `allowedClients` = runtime M2M client only, no
  `allowedAudience`, targets with no credential provider, `passRequestHeaders`
  — `infra/lib/agent-runtime-stack.ts` unchanged; infra stack tests pass (109
  targeted incl. `agent-runtime-stack.test.ts`).
- **Guard caller-token handling** (re-validation, `Authorization` override,
  header consumption, no header/token logging) — `gateway_guard/**` unchanged;
  security suite 30 passed incl. refusal/sentinel tests.
- **Fail-closed permission gate, confirmation store, PutItem-only audit** —
  `permission.py`, `confirmation.py`, `audit.py` unchanged; RF-1/RF-5,
  confirmation, fail-closed matrix and audit tests pass.
- **Read-only runtime M2M identity, additive model-registry audience
  (`webClientClientId,agentRuntimeClientId`), no hub audience (PUBLISHER
  registry only), component audiences excluding the runtime client** — infra
  unchanged; component-identities/model-registry stack tests pass; security
  identity-placement test passes.
- **Least-privilege roles** (guard `AWSLambdaBasicExecutionRole` only, no
  Function URL; gateway role invokes only the guard ARN; runtime role three
  secret scopes + `IsAuthorized` + `PutItem`) — unchanged; infra stack tests
  pass.
- **No secrets in env/logs/traces/error bodies; metric dimensions
  `Agent`/`ModelProfile`/`PrimaryProfile`/`FallbackProfile` only; failure log
  `namespace`+`error_type` only** — runtime unchanged; token/credential
  sentinels and metrics tests pass; image env/source scan clean (section 4.2).
- **Contained-error behaviour (F2), shared locked EMF emitter (F12/F13)** —
  unchanged; security/integration suites pass (30 / 39).
- **Credential-free SHA-pinned CI workflow and dependency audits** — workflow
  unchanged; pip-audit 104 deps / 0 vulns; `npm audit --omit=dev` 0 vulns.

## 6. Findings

### 6.1 Blocker / major

None. DEP-1/DOCKER-CMD (deploy blocker) is fixed and verified in code, test,
image and a running container.

### 6.2 Minor / nit (advisory, non-blocking)

| ID | Severity | Owner | Status | File:line | Finding / suggested fix |
|---|---|---|---|---|---|
| ADV-1 | minor (advisory) | agent-developer | open | `agents/sample-agent/src/galaxy_sample_agent/runtime/model.py:188-251` | `validate_provider_url` resolves and rejects blocked ranges but does not pin the validated IP (DNS-rebinding TOCTOU). Actor is platform admin; runtime is PUBLIC without VPC/metadata endpoint. Suggest pinning the validated resolved address. |
| ADV-2 | minor (advisory) | agent-developer | open | `agents/sample-agent/src/galaxy_sample_agent/runtime/model.py:350-373` | `_default_token_transport` uses urllib default redirect handling for the OAuth client-credentials exchange; LiteLLM follows redirects for `baseUrl`. Low likelihood (admin-written endpoints). Suggest disabling redirects on both transports. |
| ADV-3 | minor (advisory) | agent-developer | open | `agents/sample-agent/src/galaxy_sample_agent/runtime/errors.py:226` | `RequestEnvelope.sessionId` has `min_length=1` with no `max_length` (same as code-review F11). Suggest capping `sessionId` (128–256 chars) and rejecting oversize with 400. |
| ADV-4 | minor (advisory) | devops-engineer | open | `infra/lib/agent-runtime-stack.ts:411-419` | Runtime role trust uses `aws:SourceArn` `runtime/sample_agent*`; matches the stated design. Suggest narrowing to the exact runtime ARN when settled. |
| ADV-5 | minor (advisory) | agent-developer | **addressed** | `agents/sample-agent/Dockerfile:27-32` | Selective COPY excludes sample-agent `tests/`, `evals/`, package-internal `evals/` and `testing/`; verified absent in the built image and asserted in `test_packaging.py` (16 passed). |
| ADV-6 | minor (advisory) | agent-developer | new | `agents/sample-agent/Dockerfile:28` | `COPY packages/agent-tracing/` copies the member's `tests/` and local caches (`.coverage`, `.mypy_cache`, `.ruff_cache`) into the image (image hygiene; synthetic placeholders only, no runtime import, private image). Suggest narrowing COPY to `pyproject.toml` + `src/` and/or adding a root `.dockerignore`. Board message m-6190. |

Carried code-review advisories F3–F9, F11, F14 and S1 remain recorded in
`factory/review-code.md` with their owners; none is a security blocker. No skip,
xfail or allow-list was added to any test.

No challenge or red-flag thread was raised this cycle (no blocker or major
finding).

## 7. Checks that could not run in this checkout / remain deferred

- **Deployed AgentCore runtime smoke** — the release failed with DEP-1 and the
  failed stack `ROLLBACK_COMPLETE` blocks the next release; a person must delete
  the empty stack before the release turn. The deployed-boundary checks (H-3,
  VI-1, VI-5, H-9, live smoke) and the `@pytest.mark.cloud` integration test
  (1 skipped in the combined runs) remain pending that release; AWS session
  expired for live calls.
- **Live Langfuse secret-scan gate** — skipped (expired AWS session); offline
  gate unit tests and local sentinel tests pass.
- **`cache-ratio-live` eval case** — PENDING without a provider credential
  (deterministic runner: 6 passed, 0 failed, 1 pending, exit 0).
- **Load/soak/live latency** — not measured (deploy stage owns live
  measurements; the test report flags this missing evidence).

## 8. Conclusion

On digest `2abb00c2…` with testRun `95ed03c0-73f2-4a5c-b724-c9336b62db26:1`, the
DOCKER-CMD/DEP-1 fix starts the installed venv directly with no runtime
resolution or sync, the image runs non-root uid 10001, exposes only the
container contract on 8080, holds only the base + `agent_runtime` dependency set
(no dev group), carries no secret or credential surface, and excludes the
sample-agent `tests/`, `evals/` and `testing/` seams (ADV-5 addressed). The
image is arm64/linux, answers `GET /ping` HTTP 200 `{"status":"Healthy"}`, and
the new packaging regression pins the start command. No security-critical file
changed since the post-merge PASS; all threat-model controls hold on this
digest with fresh green suites (810 unit at 94% with 0 warnings, 30 security,
23 contract, 39 integration + 1 cloud skip, combined 69+1 both orders and 92+1
all three, 98 tracing, 6 pass/1 pending evals, 109 targeted infra/876 full
infra in the test report, clean pip-audit and npm production audit). ADV-6 is
the only new item and is a minor image-hygiene advisory; ADV-1..ADV-4 remain
carried and non-blocking, and the remaining deploy-stage checks are deferred
because the release is blocked on a person removing the empty ROLLBACK stack.

**Verdict: PASS.**
