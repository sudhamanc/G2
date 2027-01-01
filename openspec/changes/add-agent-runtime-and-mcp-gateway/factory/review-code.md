# Code review: add-agent-runtime-and-mcp-gateway (post-merge cycle — final)

**Verdict: PASS**

- Change: `add-agent-runtime-and-mcp-gateway` (stage `review-code`, post-merge cycle, attempt 1)
- Implementation digest: `cebd2751240940b97db5ecd9b585b4fef1fa644f7f45d8fe18f66eb102931af4` (equal before and after this review)
- Test receipt: `testRun 4f19fcf7-53b9-48b0-83ed-daab1909c883:1`, validation receipt `fec7fd5b-ff4d-47bb-a2c6-67a02ae05a87:1`
- Reviewed tree: merged tree at commit `7d5acf5a` (merge `8028f67c` of main `547e0c58`; INFRA-1 fix `0a4489af`; Studio repair and final fixture isolation in `7d5acf5a`).
- Reviewed delta since the cycle-3 PASS (`9039a8b2`): merged-main content (Studio admin infra wiring, orchestration `GALAXY_HUB_PUBLISH_URL` change, plan-item-sites/orchestration/seed/web-hosting files and their suites), `infra/test/capability-routing-stack.test.ts` (INFRA-1), `tests/security/test_studio_shell_and_admin.py` (Studio repair), `tests/integration/test_agent_runtime_and_mcp_gateway.py` (6-line fixture isolation), `factory/test-report.md`, `factory/log.md`. No agent-runtime source file changed: `git diff 9039a8b2..HEAD -- agents/sample-agent/src packages/agent-tracing/src` is empty; the only agent-runtime test delta is the fixture isolation below.

## Summary

The merged tree passes every check and no blocker or major finding remains. Cycle-3 conclusions hold on the merged digest `cebd2751`: the agent-runtime implementation is byte-identical since that PASS and all its suites re-run green.

### Merged `infra/bin/galaxy.ts` and `infra/lib/model-registry-stack.ts`

- `infra/bin/galaxy.ts`: net delta since cycle 3 is **one added line** — `modelRegistry: modelRegistry.apiEndpoint` in the `WebHostingStack` `apis` object (main's Studio admin wiring). Nothing was reformatted. Our task-6.4 lines are intact: `const modelRegistry = new ModelRegistryStack(...)` (with `agentRuntimeClientId: componentIdentities.agentRuntimeClientId`), the `const notifications` handle, `stackApiEndpoint(...)`, and the single `new AgentRuntimeStack(app, 'Galaxy-dev-AgentRuntime', ...)` instantiation consuming `identity`, `componentIdentities.agentRuntimeClientId`, `productCatalog.apiEndpoint`, `stackApiEndpoint(notifications, 'ApiEndpoint')` and `stackApiEndpoint(modelRegistry, 'ApiEndpoint')`. Both features share the one `modelRegistry` handle without conflict.
- `infra/lib/model-registry-stack.ts`: net delta since cycle 3 is Studio's `public readonly apiEndpoint: string` declaration and `this.apiEndpoint = modelApi.api.apiEndpoint` assignment (needed by the WebHosting wiring above). Our half is untouched: `readonly agentRuntimeClientId: string` remains **required** (no `?`), `GALAXY_AUTH_AUDIENCE` remains the additive `${props.webClientClientId},${props.agentRuntimeClientId}` (existing user and publisher callers unchanged, no secret value in env), and no other line changed.
- `infra/test/capability-routing-stack.test.ts`: `DELIVERED_STACK_NAMES` still pins the 31 delivered names including `Galaxy-dev-AgentRuntime`, `expect(names).toHaveLength(31)`, the exact-set assertion and the no-capability-routing assertion are unchanged; the only change since cycle 3 is the one-line INFRA-1 fix.

### INFRA-1 fix (`0a4489af`) — minimal and correct

`infra/test/capability-routing-stack.test.ts` adds `GALAXY_HUB_PUBLISH_URL` to the pinned `planItem.env` sorted key list (line 676), matching main's orchestration change (`infra/lib/orchestration-stack.ts:299` sets `GALAXY_HUB_PUBLISH_URL` on the plan-item function, pinned in `orchestration-stack.test.ts`). Only the declared file changed; no other expected key, value assertion, the 31-stack pin or the no-capability-routing assertion was touched. Full infra Jest: 37 suites / 876 passed; synth: 31 stacks, cdk-nag clean.

### Studio security-test repair (`d18e1ff4` / `7d5acf5a`) — minimal and non-weakening

`tests/security/test_studio_shell_and_admin.py` is the only file changed by the repair: `_base_ref()` (merge-base of HEAD with main) is replaced by the Studio change's own fixed commit range `896ec001..9ee9e47d`, used by `_changed_paths()` and `_added_lines()`; the threat-model path now reads the archived `openspec/changes/archive/2027-01-01-harden-studio-shell-and-admin/factory/threat-model.md`. No assertion is deleted, skipped or relaxed — the scope and additive-diff assertions now evaluate exactly the Studio change's own commit range (which is the property they were written to check) instead of the whole checkout against moving `main`, and the archived-path read restores the intended file. `uv run pytest tests/security/test_studio_shell_and_admin.py -q` → 15 passed (2 pre-existing Powertools idempotency warnings from the merged-main suite, unrelated to agent runtime).

### ADV-AGENT-ORDER fixture isolation — assertions retained

`tests/integration/test_agent_runtime_and_mcp_gateway.py`: the autouse `_isolate_process_state` fixture adds `Metrics().clear_metrics()` before and after each test (docstring updated); no test body or assertion changed. This removes the foreign class-level Powertools buffer leak from suites running earlier in the same process; the combined `contract + integration + security` run passes 92 passed + 1 skipped (`@pytest.mark.cloud`), and `integration + security` passes 69 + 1 skipped in both orders. Note: the production emitter is unaffected — it never reads or clears the shared buffer (`runtime/metrics.py`); the fixture only resets test process state.

### Re-verification of the whole change on the merged digest

- Agent-runtime suites unchanged and green: sample-agent 809 passed, **0 warnings** (94% lines, `runtime/metrics.py` 100%); contract 23; integration 39 + 1 cloud skipped; security 30; combined integration+security 69 + 1 skipped in both orders; combined contract+integration+security **92 passed + 1 skipped**; agent-tracing 98; deterministic evals 6 pass / 1 pending / exit 0.
- Merged-tree checks: infra full Jest 37 suites / 876 passed; `npm --prefix infra run synth` exit 0 with 31 stacks and cdk-nag clean; `npm --prefix infra run typecheck` and `lint` exit 0; `agents/sample-agent` and `packages/agent-tracing` ruff check/format and `mypy --strict src` clean; `npx openspec validate add-agent-runtime-and-mcp-gateway --strict` valid.
- Traceability: `factory/test-report.md` carries digest `cebd2751…`; all 39 `ai-agents` and 19 `model-registry` scenario rows are PASS with verbatim scenario names (0 missing); 69 ctr/int/sec and 81 unit test references all resolve to existing test functions; RF-1..RF-5 mapped.
- Cycle-1..3 findings remain resolved on this digest: F1/F2/F10 fixed; F12/F13 fixed (single locked isolated `EphemeralMetrics` emitter, foreign buffers untouched); F3–F9, F11, F14 remain advisory non-blocking (see below). Security-critical core (two-credential split, guard, gate order with User-only `IsAuthorized`, runtime-owned confirmation store, write-before-refuse conditional-`PutItem` audit, read-only runtime M2M identity, least-privilege stack, generated allowlist targets, credential-free CI workflow, runbook/demo/READMEs) unchanged and intact.

## Remaining findings — all advisory, non-blocking

| Id | Severity | Owner | Note |
|---|---|---|---|
| F3 | minor (advisory) | `agent-developer` | Live eval mode resolves via the seeded `FakeModelRegistry`/placeholder secret ARN, so `GALAXY_LIVE_EVAL=1` with the shipped case set reports `cache-ratio-live` PENDING even with a configured deployed binding credential. |
| F4 | minor (advisory) | `agent-developer` | Replay predicate `{"timeout","unavailable"}` also matches component 503/504 and gateway 503/429 responses, not only transport timeout/connection. |
| F5 | minor (advisory) | `agent-developer` | No bounded `botocore` `Config` on Secrets Manager (`secrets_cache.py`, `m2m.py`) or DynamoDB (`audit.py`) clients; `secrets_cache` holds its lock across the fetch; `PyJWKClient` default 30 s timeout. |
| F6 | minor (advisory) | `agent-developer` | Stdlib `logging.getLogger` in `gateway_client.py`, `m2m.py`, `permission.py` instead of Powertools structured logger; permission warnings lack correlation id. |
| F7 | minor (advisory) | `devops-engineer` | `auditRetentionDays` stack prop only affects output description/nag reason; runtime TTL fixed at 7,776,000 s in `audit.py`. |
| F8 | minor (advisory) | `agent-developer` | `model.run_with_fallback` remains dead production code duplicating `Runtime._run_fallback`. |
| F9 | minor (advisory) | `agent-developer` | `evals/doubles.py` `FakeProfile` defaults still carry `provider="anthropic"`/public base URL/`eval-model-haiku` unlike `evals/cases.py` neutral placeholders. |
| F11 | nit (advisory) | `agent-developer` | `RequestEnvelope.sessionId` and session-header value have no maximum length. |
| F14 | nit (advisory) | `agent-developer` | Round-1 `Metrics`-seam tests assert provider state on a provider the shared emitter deliberately ignores (vacuous assertions); stdout EMF assertions still exercise production. |
| S1 | nit (advisory) | `test-engineer` | The Studio repair drops `ls-files --others` from the scope diff (untracked files no longer counted); appropriate post-merge since the Studio change is archived at a fixed head, recorded for completeness. No action required. |

Merged-main observations not owned by this change: pre-existing `OBS-1` (cross-module contract harness caller-injection coupling) and `OBS-2` (dev-only npm audit findings; `--omit=dev` is 0); merged-main pytest suites emit pre-existing Powertools idempotency `UserWarning` messages (plan-item-sites 39, Studio security 2) unrelated to the agent-runtime metrics; merged-main web-hosting/orchestration/seed/contract files were integrated by main's own changes and are reviewed there. The scope of this cycle was the merge interaction with the agent-runtime stack/prop/audience/pins, the INFRA-1 and Studio repairs, and the agent-runtime change itself.

## Checks performed (post-merge cycle, in this checkout)

| Check | Result |
|---|---|
| `node … evidence digest add-agent-runtime-and-mcp-gateway` before and after review | `cebd2751240940b97db5ecd9b585b4fef1fa644f7f45d8fe18f66eb102931af4` both times (matches assignment) |
| `uv run --directory agents/sample-agent pytest tests -q` | 809 passed, 0 warnings |
| `uv run pytest tests/contract/... tests/integration/... tests/security/test_agent_runtime_and_mcp_gateway.py -q` (combined) | 92 passed, 1 skipped |
| `uv run pytest tests/integration/... tests/security/... -q` and reverse order | 69 passed, 1 skipped each |
| `uv run pytest tests/security/test_studio_shell_and_admin.py -q` (Studio repair) | 15 passed, 2 pre-existing warnings |
| `uv run --directory packages/agent-tracing pytest tests -q` | 98 passed |
| `uv run python -m galaxy_sample_agent.evals.runner --mode deterministic --json` | 6 passed, 0 failed, 1 pending, exit 0 |
| `npm --prefix infra test -- --runInBand` (full) | 37 suites, 876 passed |
| `npm --prefix infra run synth` | exit 0, 31 stacks incl. `Galaxy-dev-AgentRuntime`, cdk-nag clean |
| `npm --prefix infra run typecheck` and `npm --prefix infra run lint` | exit 0 |
| `uv run --directory agents/sample-agent ruff check . && ruff format --check . && mypy --strict src` | clean |
| `uv run --directory packages/agent-tracing ruff check . && mypy --strict src` | clean |
| `npx openspec validate add-agent-runtime-and-mcp-gateway --strict` | valid |
| Traceability: report digest `cebd2751…`; 39 + 19 scenario rows PASS, names verbatim; 69 ctr/int/sec + 81 unit refs resolve | 0 missing |
| Diff audit since cycle-3: agent-runtime source empty; test delta only integration fixture (5+/1-); `galaxy.ts` +1 line; `model-registry-stack.ts` +3 lines; `capability-routing-stack.test.ts` +1 line; Studio test repair scope-fixed | confirmed |
| Deployed smoke, coverage percentages re-measurement, consumed-contract Schemathesis modules on merged main | SKIP — deploy stage 9.2 / reported in test-report / main-owned modules not re-run in this review |

## Residual risk carried to the director

- Accepted residuals unchanged: R-1 (gateway confirmation-gate bypass by a holder of the runtime M2M secret plus a valid user token; component Cedar still enforces the user), R-4/A-8 (no per-user throttle or token budget), and deploy-stage items VI-1/VI-4/VI-5/VI-6, A-6/H-9 and the live cache-ratio measurement. The advisories above are quality/observability improvements and do not block release. The change is accepted; the merged tree and digest `cebd2751` are the implementation reviewed.
