# Code review: add-agent-runtime-and-mcp-gateway (DOCKER-CMD fix cycle — final)

**Verdict: PASS**

- Change: `add-agent-runtime-and-mcp-gateway` (stage `review-code`, DOCKER-CMD fix cycle, attempt 1)
- Implementation digest: `2abb00c2ce724fa317fc97c24480b3fdf363bb0e0f641e4580dcd992cea58619` (equal before and after this review)
- Test receipt: `testRun 95ed03c0-73f2-4a5c-b724-c9336b62db26:1`, validation receipt `fec7fd5b-ff4d-47bb-a2c6-67a02ae05a87:1`
- Reviewed tree: HEAD `56b0d56f`; the fix is commit `cbd5cb23` (DOCKER-CMD / DEP-1, ADV-5); `git diff cbd5cb23..HEAD` on `agents`, `infra`, `packages`, `tests`, `.github`, `pyproject.toml`, `uv.lock` is empty (HEAD only adds factory test-report records).
- Reviewed delta since the previous post-merge PASS (`7d5acf5a`): `agents/sample-agent/Dockerfile`, `agents/sample-agent/tests/test_packaging.py`, `factory/test-report.md`, `factory/deploy-report.md`, `factory/log.md`. No runtime source file changed: the agent-runtime implementation is unchanged since the cycle-3 PASS and every prior conclusion holds on digest `2abb00c2`.

## Summary

The failed dev release (DEP-1) was caused by the container command, not by the runtime code: `CMD ["uv","run",...]` re-synced the root workspace at container start in an image that carries only `packages/agent-tracing` and `agents/sample-agent`, so `uv` failed on the absent dev-group workspace member and AgentCore marked the runtime `CREATE_FAILED` ("runtime process exited unexpectedly"). Commit `cbd5cb23` fixes the start command and tightens the image copy; both are verified in code, by tests, and independently in a locally built linux/arm64 image and running container. No blocker or major finding remains.

### DOCKER-CMD fix — verified

- **`agents/sample-agent/Dockerfile`**: `CMD ["/app/.venv/bin/python","-m","galaxy_sample_agent.runtime.app"]` — the already-installed virtual environment's interpreter is executed directly; no `uv`, `uvx`, `run`, `sync`, `lock`, `pip`, `poetry` or `pdm` token in the start command, and no `ENTRYPOINT` prefix. `UV_PROJECT_ENVIRONMENT=/app/.venv` matches the CMD path; `uv sync --frozen --no-dev --extra agent_runtime --package galaxy-sample-agent` at build time remains the only dependency operation.
- **Container contract preserved**: base `ghcr.io/astral-sh/uv:python3.13-bookworm-slim` (Python 3.13; no amd64/x86_64 reference; arm64 supplied by the build platform — CDK asset `Platform.LINUX_ARM64` and `docker buildx build --platform linux/arm64`), `WORKDIR /app`, non-root `USER galaxy` (uid 10001), `EXPOSE 8080`, no secret or credential in the Dockerfile, no dev dependency group (`--no-dev`), only the `agent_runtime` extra installed.
- **ADV-5 selective COPY**: the whole `agents/sample-agent/` directory is no longer copied; the image copies only `pyproject.toml`, the package top-level `*.py` (`__init__.py`, `auth.py`), `runtime/` and `gateway_guard/`. `agents/sample-agent/tests`, `agents/sample-agent/evals`, package-internal `evals/` and `testing/` are absent. Verified by running the built image: `/app/agents/sample-agent/tests`, `/app/agents/sample-agent/evals`, `/app/agents/sample-agent/src/galaxy_sample_agent/evals` and `.../testing` are all absent; `/app/.venv/bin/python` imports `galaxy_sample_agent.runtime.app` (`PING_RESPONSE {'status': 'Healthy'}`), `runtime.entrypoint.handle_request`, `runtime.metrics` and `gateway_guard.handler.lambda_handler` successfully (production code has no import of `evals`/`testing`, per the A-7 test).
- **Independent image/container check (this review, on `galaxy-sample-agent:test-95ed03c0`)**: `docker image inspect` → `architecture=arm64 os=linux cmd=["/app/.venv/bin/python","-m","galaxy_sample_agent.runtime.app"] user=galaxy`; a container started from it answered `GET /ping` → HTTP 200 `{"status":"Healthy"}`; `docker exec id` → `uid=10001(galaxy) gid=10001(galaxy) groups=10001(galaxy)`; container stopped and removed (no residue).
- **Regression test is meaningful**: `test_packaging__container_cmd_does_not_resolve_or_sync_at_runtime` parses the Dockerfile `CMD` JSON, asserts it equals the direct-venv `RUNTIME_CMD`, asserts `cmd[0] == "/app/.venv/bin/python"`, checks every token against the resolution-token set (which contains `uv`, `uvx`, `run`, `sync`, `lock`, `pip`, `pip3`, `poetry`, `pdm`), asserts no `ENTRYPOINT`, and asserts `UV_PROJECT_ENVIRONMENT=/app/.venv`. On the old `uv run …` CMD it fails on `cmd[0]` and on the `uv`/`run` tokens — verified by inspection of the assertions (no runtime code could pass while `uv` remains in `CMD`). `test_packaging__dockerfile_matches_runtime_container_contract` additionally asserts the selective COPY lines and that the whole-directory COPY and the four excluded paths are absent; both tests run in the 810-test sample-agent suite (0 warnings).
- **Deploy report**: `factory/deploy-report.md` records the two failed `node scripts/release.mjs apply --target=dev` attempts (exit 1), the DEP-1 root cause and the DOCKER-CMD fix direction, dev state (30 existing stacks at `bc5bf8bd`; `Galaxy-dev-AgentRuntime` empty `ROLLBACK_COMPLETE` blocking future releases until a person deletes it; `ComponentIdentities` runtime client and `ModelRegistry` additive audience already in dev; no AgentCore resources created), cost note, rollback guidance and the operator-pending steps. No secret value appears. The pending human deletion of the empty `ROLLBACK_COMPLETE` stack and the release re-run / task 9.2 smoke legs are correctly recorded as operator/deploy-stage actions outside this review.

### Rest of the change on digest `2abb00c2`

- Source diff since the cycle-3 PASS is empty; the only non-factory changes since `7d5acf5a` are the Dockerfile and `test_packaging.py`. All earlier conclusions stand: two-credential split and guard token consumption/`Authorization` override; gate order with User-only `IsAuthorized` fail-closed; runtime-owned confirmation store; write-before-refuse conditional-`PutItem` audit; single locked isolated `EphemeralMetrics` emitter (F12/F13) with foreign buffers untouched; F2 containment with `X-Correlation-Id` echoed; least-privilege stack and `RUNTIME_REGISTRY`; generated allowlist-pruned target specs; credential-free SHA-pinned CI workflow; runbook/demo/READMEs.
- Merged infra from the previous cycle unchanged: `infra/bin/galaxy.ts` keeps the single additive `AgentRuntimeStack` wiring and shared `modelRegistry` handle; `ModelRegistryStack` keeps the required `agentRuntimeClientId` prop and additive `GALAXY_AUTH_AUDIENCE`; 31-stack pin unchanged; INFRA-1 pin (one key) and Studio test repair (fixed range + archived path, no assertion loosened) unchanged.
- Traceability: `factory/test-report.md` carries digest `2abb00c2…`; all 39 `ai-agents` and 19 `model-registry` scenario rows PASS with verbatim scenario names (0 missing); 69 ctr/int/sec and 81 unit references resolve to existing tests; RF-1..RF-5 mapped; Docker build/container evidence and DOCKER-CMD/DEP-1/ADV-5 dispositions recorded.

## Remaining findings — all advisory, non-blocking

| Id | Severity | Owner | Note |
|---|---|---|---|
| F3 | minor (advisory) | `agent-developer` | Live eval mode resolves via the seeded `FakeModelRegistry`/placeholder secret ARN; `GALAXY_LIVE_EVAL=1` with the shipped case set reports `cache-ratio-live` PENDING even with a deployed binding credential. |
| F4 | minor (advisory) | `agent-developer` | Replay predicate `{"timeout","unavailable"}` also matches component 503/504 and gateway 503/429, not only transport timeout/connection. |
| F5 | minor (advisory) | `agent-developer` | No bounded `botocore` `Config` on Secrets Manager (`secrets_cache.py`, `m2m.py`) or DynamoDB (`audit.py`) clients; `secrets_cache` holds its lock across the fetch; `PyJWKClient` default 30 s timeout. |
| F6 | minor (advisory) | `agent-developer` | Stdlib `logging.getLogger` in `gateway_client.py`, `m2m.py`, `permission.py` instead of Powertools structured logger; permission warnings lack correlation id. |
| F7 | minor (advisory) | `devops-engineer` | `auditRetentionDays` stack prop only affects output description/nag reason; runtime TTL fixed at 7,776,000 s in `audit.py`. |
| F8 | minor (advisory) | `agent-developer` | `model.run_with_fallback` remains dead production code duplicating `Runtime._run_fallback`. |
| F9 | minor (advisory) | `agent-developer` | `evals/doubles.py` `FakeProfile` defaults carry `provider="anthropic"`/public base URL/`eval-model-haiku` unlike `evals/cases.py` neutral placeholders. |
| F11 | nit (advisory) | `agent-developer` | `RequestEnvelope.sessionId` and session-header value have no maximum length. |
| F14 | nit (advisory) | `agent-developer` | Round-1 `Metrics`-seam tests assert provider state on a provider the shared emitter ignores (vacuous assertions); stdout EMF assertions still exercise production. |
| S1 | nit (advisory) | `test-engineer` | Studio repair drops `ls-files --others` from the scope diff; appropriate post-merge, assertions unchanged. |
| F15 | nit (advisory) | `agent-developer` | **New (ADV-5 residual, image hygiene):** `COPY packages/agent-tracing/ ./packages/agent-tracing/` still lands `packages/agent-tracing/tests` (and `README.md`) in the runtime image, and in ad-hoc `docker buildx` builds from a developer checkout with no root `.dockerignore` it also copies untracked caches (`.coverage`, `.mypy_cache`, `.ruff_cache`, observed in the test image). The deployed CDK asset excludes those caches via `RUNTIME_ARTIFACT_EXCLUDES` but not `packages/agent-tracing/tests`. No functional or secret impact; tighten with a selective COPY of `packages/agent-tracing/pyproject.toml` + `src/` and a `.dockerignore` for the local build context. |

Merged/other-feature observations unchanged: pre-existing `OBS-1` (cross-module contract harness coupling) and `OBS-2` (dev-only npm audit findings; `--omit=dev` is 0); merged-main pytest suites emit pre-existing Powertools idempotency warnings (plan-item-sites, Studio security) unrelated to the agent runtime.

## Checks performed (DOCKER-CMD fix cycle, in this checkout)

| Check | Result |
|---|---|
| `node … evidence digest add-agent-runtime-and-mcp-gateway` before and after review | `2abb00c2ce724fa317fc97c24480b3fdf363bb0e0f641e4580dcd992cea58619` both times (matches assignment) |
| `uv run --directory agents/sample-agent pytest tests -q` | 810 passed, 0 warnings |
| `uv run pytest tests/contract/... tests/integration/... tests/security/test_agent_runtime_and_mcp_gateway.py -q` (combined) | 92 passed, 1 skipped |
| `uv run pytest tests/integration/... tests/security/... -q` and reverse order | 69 passed, 1 skipped each |
| `uv run --directory packages/agent-tracing pytest tests -q` | 98 passed |
| `uv run python -m galaxy_sample_agent.evals.runner --mode deterministic --json` | 6 passed, 0 failed, 1 pending, exit 0 |
| `npm --prefix infra test -- --runInBand` (full) | 37 suites, 876 passed |
| `uv run pytest tests/security/test_studio_shell_and_admin.py -q` | 15 passed (2 pre-existing warnings) |
| `npm --prefix infra run typecheck` and `npm --prefix infra run lint` | exit 0 |
| `uv run --directory agents/sample-agent ruff check . && ruff format --check . && mypy --strict src` | clean (54 files formatted, 30 source files) |
| `uv run --directory packages/agent-tracing ruff check . && mypy --strict src` | clean |
| `npx openspec validate add-agent-runtime-and-mcp-gateway --strict` | valid |
| Docker: `docker image inspect galaxy-sample-agent:test-95ed03c0` | `architecture=arm64 os=linux cmd=["/app/.venv/bin/python","-m","galaxy_sample_agent.runtime.app"] user=galaxy` |
| Docker: run container, `GET /ping`, `id`, excluded paths, `/app/.venv/bin/python` imports, stop/remove | HTTP 200 `{"status":"Healthy"}`; uid=10001(galaxy); sample-agent tests/evals/internal evals/testing absent; imports of runtime.app, entrypoint, metrics, gateway_guard.handler resolve; container stopped/removed |
| Diff audit `cbd5cb23..HEAD` on agents/infra/packages/tests/.github/pyproject/uv.lock | empty (HEAD only factory records) |
| Traceability: report digest `2abb00c2…`; 39 + 19 scenario rows PASS, names verbatim; 69 ctr/int/sec + 81 unit refs resolve | 0 missing |
| Deployed AgentCore smoke (task 9.2) and the release re-run | SKIP — pending operator deletion of the empty `ROLLBACK_COMPLETE` stack, the human-approved release turn and task 9.2 operator legs recorded in `factory/deploy-report.md` |

## Residual risk carried to the director

- The implementation is accepted on digest `2abb00c2`; no blocker or major finding remains. Advisories above (including the new F15 image-hygiene nit) are non-blocking.
- Deploy state: `Galaxy-dev-AgentRuntime` is an empty `ROLLBACK_COMPLETE` stack that blocks every future release until a person runs `aws cloudformation delete-stack --stack-name Galaxy-dev-AgentRuntime --profile aws-toolkit --region us-east-2`; the release command must then be re-run once (human-approved turn) and the task 9.2 smoke legs executed (`aws login --profile aws-toolkit` needed). Accepted residuals R-1, R-4/A-8 and deploy-stage items VI-1/VI-4/VI-5/VI-6, A-6/H-9 and the live cache-ratio measurement remain pending deploy stage 9.2.


## Post-archive review cycle (applied from board message m-6227)

Verdict PASS on digest 270ab2e608d3ef4cff05a3322a3eaebbb470bb6e792da20984994cfb53c6399c and testRun ff26502f-e4d7-42be-b2d4-aa8f794961e5:1 (validation 8955a15b-2e1f-4355-bdd0-c6a0eeac0573:1). No product file changed since the DOCKER-CMD review; the delta is the archive move, synced specs, the one-line row 8 Capabilities edit, the deploy-report attribution correction and factory records. Full cross-check detail is in board message m-6227. Remaining advisories (F3-F9, F11, F14, S1, F15) non-blocking; new advisory nit F16 on operator-pending live 9.2 legs. No blocker or major remains.
