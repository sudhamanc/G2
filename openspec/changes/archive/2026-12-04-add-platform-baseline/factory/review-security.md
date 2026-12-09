# Security review — add-platform-baseline

Reviewer: security-reviewer · Date: 2026-12-04 · Mode: code
Branch: `change/add-platform-baseline` · Inputs: threat-model.md, design.md, contracts/openapi/health.yaml, test-report.md, audit-notes.md, full diff vs main.

## Verdict

**PASS** — no blocker or major findings. Three minor findings recorded (none blocking).

---

## 1. Threat-model mitigations verified in code

| Mitigation | Verified? | Evidence |
|---|---|---|
| **TM-02** — CDK assertion that deployed env never has `HEALTH_FORCE_FAIL`, always non-empty `BUILD_VERSION` | **Yes** | `infra/test/baseline-stack.test.ts:79-93` asserts both (`not.toHaveProperty('HEALTH_FORCE_FAIL')`, `BUILD_VERSION` defined and non-empty). Stack itself sets only `BUILD_VERSION` (`baseline-stack.ts:56`) |
| **TM-03** — smoke-test URL guard | **Yes** | `scripts/smoke-test.mjs:51-78`: https-only + `*.execute-api.us-east-2.amazonaws.com` host pattern; explicit `--allow-url` override that logs the bypass. Guard applied to both CLI arg and outputs-file URL. Covered by committed tests (`tests/scripts/smoke-test.test.mjs`, 6 tests incl. guard cases per test-report) |
| Stage throttle | **Yes** | `baseline-stack.ts:66` sets `{rateLimit: 50, burstLimit: 100}` (tighter than the construct default); asserted in `baseline-stack.test.ts:44-53` |
| Access logs | **Yes** | `galaxy-http-api.ts:80-98`: explicit `$default` stage (`createDefaultStage: false`), JSON access logs to a dedicated 14-day log group; asserted in test |
| GET-only route | **Yes** | `baseline-stack.ts:71-75` registers only `HttpMethod.GET`; `RouteKey: 'GET /health'` asserted. Handler reads no request data (`handler.py:52-74` — `event` unused) |
| No secrets/PII in responses | **Yes** | Response is exactly `{status, version}`; `HealthStatus` is `additionalProperties: false`; 500 body is a fixed TMF Error subset with `str(exc)` of a fixed-string exception only; no stack traces. `git grep -nE "(api[_-]?key|secret|password|token)\s*[:=]"` across the repo (excluding locks/docs/openspec): **zero hits** |
| Dependency audits (§8.6) | **Yes** | `npm audit --omit=dev` re-run by this reviewer: **0 vulnerabilities**. `uvx pip-audit` against the frozen lock export: clean per `audit-notes.md` (17 pinned packages, dev toolchain only; no runtime deps in `services/health`) |
| No `eval`/`exec`, no unsafe deserialization, no templating | **Yes** | `git grep` for `eval(`/`exec(`/`dangerouslySetInnerHTML`/`localStorage`: zero hits in scope. Only `execFileSync` calls are fixed-argv (`uv`, `git`) — no shell interpolation |
| Frontend checks (tokens in localStorage, CSP, innerHTML) | N/A | No UI in this change |
| Agent checks (tool allowlists, untrusted content) | N/A | No agents in this change |

## 2. cdk-nag suppressions assessed (handoff question)

Three acknowledged suppressions in `bin/galaxy.ts` (design predicted one; the deviation is recorded in the factory log and test-report observation 2). Each carries a written reason:

| ID | Reason sound? | Assessment |
|---|---|---|
| `AwsSolutions-APIG4` (unauthenticated API) | **Yes** | Matches the threat model's accepted deviation exactly: no-data, no-side-effect, GET-only probe; throttle + access logs bound it; `GalaxyHttpApi.authorizer` seam makes the `add-identity-access` revisit a one-property change. Contract declares `security: []` explicitly. |
| `AwsSolutions-IAM4` (managed policy on Lambda role) | **Yes, with a note** | See finding SR-01 below. |
| `AwsSolutions-L1` (Python 3.13 vs latest known runtime) | **Yes** | AGENTS.md §5 hard-pins Python 3.13; cdk-nag compares against the newest runtime in aws-cdk-lib 2.278. Galaxy cannot target 3.15 without an OpenSpec change. Sound. |

Suppression count stayed at 3 with reasons — no silent growth. `npm run infra:check` (synth + nag) exits 0 per test-report.

## 3. Lambda execution role re-verification (handoff question)

The threat model (L1) assumed a CDK-generated role with **inline** logs-only policies scoped to the function's own log group. The build instead ships CDK's default role with the **AWS-managed `AWSLambdaBasicExecutionRole`** policy (acknowledged via IAM4).

Assessment: **acceptable for this change**. `AWSLambdaBasicExecutionRole` grants only `logs:CreateLogGroup`, `logs:CreateLogStream`, `logs:PutLogEvents` — no data-plane, no S3, no ECR, no VPC, no wildcard beyond `*` resources on logs. The delta vs the threat-model assumption is scope breadth (all log groups in the account vs the function's own), not privilege class. The role still cannot reach any Galaxy data (none exists), cannot be a pivot beyond writing log lines, and the trust policy is `lambda.amazonaws.com` only. `lambda:InvokeFunction` is granted only to the API Gateway principal via `HttpLambdaIntegration`. Recorded as minor SR-01 for tightening when the shared constructs mature.

## 4. Findings

| ID | Severity | File:line | Finding | Fix guidance | Owner |
|---|---|---|---|---|---|
| SR-01 | minor | `infra/bin/galaxy.ts:60-66`, `infra/lib/constructs/galaxy-python-function.ts` | Execution role uses the account-wide `AWSLambdaBasicExecutionRole` managed policy instead of the threat model's inline policy scoped to the function's own log group. Privilege class is still logs-only; impact is minimal (a compromised handler could write log lines to other log groups). | When `GalaxyDurableFunction` / the shared construct set matures, replace the default role with an inline policy scoped to the function's own log group ARN (or pass `onEvent`-style custom role), and drop the IAM4 suppression. Not worth churn in this change. | devops-engineer |
| SR-02 | minor | `infra/lib/constructs/galaxy-python-function.ts:145` | Docker bundling fallback runs `pip install --quiet uv` **unpinned** — the build tool version varies by day. Dependencies themselves come from the frozen lock, so impact is limited to toolchain reproducibility, not deployed-code integrity. | Pin the uv version in the Docker command (e.g. `uv==<pinned>`) or read it from a committed constraint, so local and Docker bundling produce equivalent assets. | devops-engineer |
| SR-03 | minor | `infra/bin/galaxy.ts:71-77` | The L1 suppression is a point-in-time statement: as aws-cdk-lib advances and Python 3.13 approaches AWS deprecation, the reason ages. | Track runtime upgrades in the roadmap; when AWS deprecates 3.13, an OpenSpec change bumps §5 and the suppression is revisited together. No action now. | technical-designer (roadmap note) |

No blocker or major findings. TM-01 (git-SHA fingerprint on the public endpoint) and TM-04 (cost ceiling) remain recorded minors from the threat model, unchanged by this review; both are already assigned (change 3 / none).

## 5. Checklist summary (AGENTS.md §8.6 / review protocol)

- **Access:** every route authenticated — deviation is the recorded, bounded `/health` unauthenticated exposure (accepted in threat model; revisit committed in `add-identity-access`). No other routes exist. Least-privilege IAM: logs-only role (SR-01 note). `cdk synth` + cdk-nag clean (verified via test-report `infra:check` exit 0).
- **Input handling:** no request parsing at all in the handler; no SQL; no `eval`/`exec`; no deserialization of untrusted input; no templating/JSONata. Smoke-test URL validated (TM-03).
- **Secrets:** none exist, none introduced; `git grep` clean; nothing in logs, events or step results (no events/steps in this change); no model API keys anywhere.
- **Dependencies:** `npm audit --omit=dev` re-run here: 0 vulnerabilities; `pip-audit` clean per audit-notes (frozen lock).
- **Frontend:** N/A. **Agents:** N/A.

---

```handoff
status: PASS
change: add-platform-baseline
stage: review-security
agent: security-reviewer
summary: Security review of add-platform-baseline is PASS. All threat-model mitigations verified in code: TM-02 CDK assertion, TM-03 smoke-test URL guard, stage throttle 50/100, JSON access logs to a dedicated 14-day log group, GET-only route, fixed no-secrets response schema; git grep for secrets is clean and npm audit re-run shows 0 vulnerabilities. The three cdk-nag suppressions (APIG4, IAM4, L1) all carry sound written reasons, and the AWSLambdaBasicExecutionRole managed policy is acceptable (logs-only privilege class) with a recorded tightening path. Three minor findings (role scoping, unpinned uv in the Docker bundling fallback, L1 suppression aging) — none blocking.
artifacts:
  - openspec/changes/add-platform-baseline/factory/review-security.md
issues:
  - id: review-security-1
    severity: minor
    owner: devops-engineer
    detail: SR-01 — Lambda execution role uses account-wide AWSLambdaBasicExecutionRole instead of the threat model's inline logs-only policy scoped to the function's own log group; tighten when the shared constructs mature and drop the IAM4 suppression.
  - id: review-security-2
    severity: minor
    owner: devops-engineer
    detail: SR-02 — Docker bundling fallback installs unpinned uv from PyPI (galaxy-python-function.ts:145); pin the uv version for reproducible builds.
  - id: review-security-3
    severity: minor
    owner: technical-designer
    detail: SR-03 — L1 suppression reason is point-in-time; track the Python 3.13 deprecation horizon in the roadmap and revisit via an OpenSpec change when AWS deprecates it.
questions: []
next: factory
```