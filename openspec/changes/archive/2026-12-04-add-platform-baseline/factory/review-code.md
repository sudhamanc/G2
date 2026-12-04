# Code review: add-platform-baseline

Verdict: **PASS** (minors and nits only — listed for follow-up)

Reviewer: code-reviewer · 2026-12-04 · branch `change/add-platform-baseline` @ 9e8470a
Scope: full diff vs `main` (42 files, ~11.9k insertions incl. lockfiles), per the handoff's files-changed list.

## Summary

The implementation matches the specs, design and contracts closely. Every spec requirement has a corresponding implementation and named tests; the health handler conforms exactly to `contracts/openapi/health.yaml` (verified field-by-field, including `additionalProperties: false`); the CDK app enforces region confinement, required tags and cdk-nag at synth time with three acknowledged suppressions, each carrying a written reason (the L1 reason was independently verified: aws-cdk-lib in this workspace does know `PYTHON_3_15`); the tooling scripts are glob/marker-driven with auto-pickup as specified. All gates were re-run from scratch for this review and pass: `npm run check` (exit 0), `npm run infra:check` (synth + nag, exit 0), `node --test tests/scripts/` (6/6), Schemathesis contract test (1/1). Code standards (§8.5) are met: typed everywhere (`mypy --strict`, `tsc --strict`), no `print`, thin handlers, no secrets, correlation-free by design (galaxy_common arrives in change 2).

## Verification performed

- Re-ran `npm run check`, `npm run infra:check`, `node --test tests/scripts/`, `uv run --with schemathesis pytest tests/contract -q` — all green.
- Handler vs contract: 200 body is exactly `{status:"ok", version}` (satisfies `HealthStatus` incl. `additionalProperties: false`); 500 body carries non-empty `code`/`reason` plus `message`/`status` (satisfies `HealthError`); 429 is the only 4XX and is declared; GET-only routing asserted in `infra/test/baseline-stack.test.ts` (`RouteKey: 'GET /health'`).
- Suppressions in `infra/bin/galaxy.ts`: APIG4 (intentional unauthenticated probe, design §Nag), IAM4 (CDK default `AWSLambdaBasicExecutionRole`), L1 (Galaxy mandates Python 3.13 per AGENTS.md §5; cdk-nag compares against python3.15 — confirmed present in the installed aws-cdk-lib). All three have written reasons; the deviation from design's "exactly one" was accepted by the factory (log §10) and is re-flagged for the security reviewer.
- `baseline-stack.ts` entry path (`infra/lib` → repo root → `services/health`) is correct; design.md's snippet shows one extra `..` — the code is right, the doc snippet is off (doc-only nit, not tracked).
- Aspect priority handling (`RequiredTagsCheck` at `AspectPriority.READONLY`) is correct and well-documented; the false-missing-tag race it avoids is real.

## Findings

### RC-01 — minor — `scripts/smoke-test.mjs:38-39` — env-var numbers are not validated

**Problem:** `Number(process.env.SMOKE_POLL_INTERVAL_S ?? 5)` and the timeout equivalent accept any string. A non-numeric value yields `NaN`: a `NaN` timeout makes the poll loop never run (instant exit 1 with "within NaNs seconds"); a `NaN` interval makes `setTimeout(NaN)` fire immediately, busy-looping until the deadline.
**Why it matters:** the smoke test is the deploy gate; a typo'd env var should fail loudly at startup, not produce a confusing instant failure or a hot loop.
**Suggested fix:** parse with validation — reject non-finite or ≤ 0 values with `usageError` (exit 2).
**Owner:** devops-engineer

### RC-02 — minor — `services/health/src/galaxy_health/handler.py:73` — only `HealthCheckError` is caught

**Problem:** any unexpected exception propagates out of the handler; API Gateway then answers 502 with a body that matches no response declared in `contracts/openapi/health.yaml` (only 200/429/500 are declared).
**Why it matters:** a liveness probe should always answer per its contract; a future code change introducing an unexpected error would silently break the declared response set and the smoke test's diagnostics.
**Suggested fix:** add a final `except Exception` that returns the same TMF-shaped 500 with a generic message (no exception detail beyond a fixed string, keeping the no-secrets rule). The design specifies the current shape, so this is a hardening follow-up, not a spec violation.
**Owner:** backend-developer

### RC-03 — minor — root tooling does not run `tests/contract/` or `tests/scripts/`

**Problem:** `scripts/workspace-tasks.mjs` discovers component workspaces only; the Schemathesis contract test and the smoke-script tests run via separate documented commands. `npm run check` therefore does not exercise them.
**Why it matters:** the spec's one-command requirement is technically met (it covers lint/typecheck/unit tests of workspaces), but a single command that runs *everything* reduces the chance a regression in these suites goes unnoticed. The test report already records this as an observation.
**Suggested fix:** add a root `test:all` (or extend `check`) that also runs `node --test tests/scripts/` and the ephemerally-provided Schemathesis run.
**Owner:** devops-engineer

### RC-04 — nit — `scripts/workspace-tasks.mjs:152` — dead skip-detection branch

**Problem:** `npm run <task> --if-present` exits 0 silently when the script is missing, so the `/is missing from|no script named/` regex never matches; the "skip" branch is unreachable. Harmless, but misleading to readers.
**Suggested fix:** drop the regex branch or replace it with a pre-check of the workspace's `package.json` scripts.
**Owner:** devops-engineer

### RC-05 — nit — `infra/lib/aspects.ts:25` — token regions print as raw tokens

**Problem:** for an environment-agnostic stack, `Stack.region` is an unresolved token, so the error message prints the token string (e.g. `${Token[AWS.Region.4]}`) rather than the intended `<environment-agnostic>` placeholder (which only triggers for `undefined`).
**Suggested fix:** use the placeholder when `Token.isUnresolved(region)` too.
**Owner:** devops-engineer

### RC-06 — nit — `infra/package.json:10` — `jest --passWithNoTests` weakens the guard

**Problem:** the flag would mask an accidentally deleted or misconfigured test suite. Tests exist today, but the flag removes the safety net.
**Suggested fix:** remove `--passWithNoTests` once test suites are guaranteed present (they are).
**Owner:** devops-engineer

### RC-07 — nit — `infra/tsconfig.json` — `strictPropertyInitialization: false`

**Problem:** standard CDK app-template setting, but it weakens `strict` for a repo whose standard is `tsc --strict` (AGENTS.md §8.5).
**Suggested fix:** revisit when the first class with required initialized properties appears; document the choice in `infra/README.md` (task 6.1) meanwhile.
**Owner:** devops-engineer

### RC-08 — nit — `scripts/smoke-test.mjs:52` — URL guard hard-codes us-east-2

**Problem:** the TM-03 guard accepts only `*.execute-api.us-east-2.amazonaws.com`. Consistent with the region-confinement rule today, but if the designated region ever changes the script silently rejects valid URLs with a confusing message.
**Suggested fix:** derive the region from the same constant the aspects use, or add a comment cross-referencing AGENTS.md §7 (partly present already).
**Owner:** devops-engineer

## What was done well

- **Contract fidelity:** handler, OpenAPI file, WSGI harness and smoke-test validation all agree on the same contract; the contract test proves non-vacuity against a deliberately broken app.
- **Gates fail closed and are tested:** both aspects have negative tests naming the offender; the TM-02 regression guard makes the test-only failure toggle unreachable in deployed config by assertion, not by convention.
- **The authorizer seam is real:** `GalaxyHttpApi`'s optional JWT authorizer is exercised by a test that asserts the rendered `AWS::ApiGatewayV2::Authorizer` and route wiring — change 3 genuinely gets a one-property retrofit.
- **Bundling design:** uv local bundling with aarch64 wheel targeting and a Docker fallback, with `--frozen` making a stale lock a synth error, is the right shape; the fixture-based construct test runs the real bundler offline.
- **Honest documentation:** the three-suppression deviation, the excluded `unsupported_method` check and the 500-path unreachability are each documented with reasons at the point of use.
- **Test quality:** tests assert observable behavior (status codes, body fields, rendered template properties, exit codes), cover error paths, and are deterministic (controlled env, local stubs, short timeouts).

---

```handoff
status: PASS
change: add-platform-baseline
stage: review-code
agent: code-reviewer
summary: Implementation matches specs, design and contracts; all gates re-run green (npm run check, infra:check with zero nag findings, smoke-script and Schemathesis suites). Handler conforms exactly to health.yaml; the three cdk-nag suppressions each carry written reasons and the L1 reason was independently verified. Eight follow-up findings (3 minor, 5 nit), none blocking: smoke-test env-var validation, handler catch-all, root test wiring for tests/contract and tests/scripts, and small robustness nits in the tooling scripts and tsconfig.
artifacts:
  - openspec/changes/add-platform-baseline/factory/review-code.md
issues:
  - id: review-code-1
    severity: minor
    owner: devops-engineer
    detail: scripts/smoke-test.mjs:38-39 — non-numeric SMOKE_TIMEOUT_S/SMOKE_POLL_INTERVAL_S yield NaN (instant exit 1 or busy-loop); validate and exit 2 on bad values.
  - id: review-code-2
    severity: minor
    owner: backend-developer
    detail: services/health/src/galaxy_health/handler.py:73 — only HealthCheckError is caught; an unexpected exception produces a 502 body outside the declared contract; add a generic catch-all 500 in TMF shape.
  - id: review-code-3
    severity: minor
    owner: devops-engineer
    detail: root tooling does not run tests/contract/ or tests/scripts/; add a root test:all (or extend check) so one command runs every suite.
questions: []
next: factory
```