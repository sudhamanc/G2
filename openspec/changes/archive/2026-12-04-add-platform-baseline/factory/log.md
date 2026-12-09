# Factory log: add-platform-baseline

## 1. scope · product-analyst · PASS · 2026-12-04T05:00Z
Initiative decision: the "foundation first" requirement is an initiative of four ordered changes (add-platform-baseline → add-py-common-library → add-identity-access → add-event-hub), not a single change. Roadmap written with dependencies, capabilities, demo narrative and assumptions. The human's foundation-first choice overrides skeleton-first sequencing; walking skeleton scheduled as the next initiative.
- Artifacts: docs/roadmap/platform-foundations.md
- Issues: none
- Decision: Start Stage 2 (requirements) for change 1, add-platform-baseline. Its dependencies are satisfied (none).

## 2. requirements · product-analyst · PASS · 2026-12-04T05:10Z
proposal.md and specs/platform-baseline/spec.md written: 12 ADDED requirements with WHEN/THEN scenarios covering deploy outcome, idempotency, region confinement, tagging, zero-finding compliance gate, health endpoint success/failure, smoke test, cost-minimal idle footprint, component-group isolation and one-command tooling. Specs avoid library/AWS names. `npx openspec status` shows proposal+specs done; `npx openspec validate add-platform-baseline --strict` passes (verified by factory).
- Artifacts: openspec/changes/add-platform-baseline/proposal.md, openspec/changes/add-platform-baseline/specs/platform-baseline/spec.md
- Issues: none
- Decision: Gate PASS. Proceed to Stage 3 (HLD) with solution-architect.

## 3. hld · solution-architect · PASS · 2026-12-04T05:25Z
HLD written in design.md: CDK skeleton in infra/ (bin/galaxy.ts pins us-east-2; lib/baseline-stack.ts first of one-stack-per-component-group layout), synth-time region/tagging/cdk-nag aspects as deploy gates, HTTP API + Python Lambda health workload with test-only failure toggle, shared constructs with optional-authorizer seam for change 3, glob-driven uv/npm workspace tooling, polling smoke test. No ADRs needed; unauthenticated health endpoint flagged as recorded assumption deferred to add-identity-access. `## High-level design` section present; validate --strict passes (verified by factory).
- Artifacts: openspec/changes/add-platform-baseline/design.md
- Issues: none
- Decision: Gate PASS. Proceed to Stage 4 (LLD) with technical-designer; answer its six open questions in the LLD.

## 4. lld · technical-designer · PASS · 2026-12-04T05:45Z
Detailed design written: CDK app (bin/galaxy.ts pinned us-east-2, Galaxy-dev-Baseline stack), synth-time RegionConfinementCheck + RequiredTagsCheck aspects, cdk-nag v3 with one written suppression (AwsSolutions-APIG4), GalaxyHttpApi (optional JWT-authorizer seam) + GalaxyPythonFunction (uv local bundling, Docker fallback) constructs, stdlib-only health handler with BUILD_VERSION and HEALTH_FORCE_FAIL toggle, glob-driven workspace tooling + smoke-test scripts. contracts/openapi/health.yaml created and Redocly-lint clean; no asyncapi (no events). All HLD open questions answered. `## Detailed design` present; validate --strict passes (verified by factory).
- Artifacts: openspec/changes/add-platform-baseline/design.md, contracts/openapi/health.yaml
- Issues: none
- Decision: Gate PASS. Proceed to Stage 5 (threat model) with security-reviewer; the unauthenticated health endpoint assumption is the item to scrutinize.

## 5. threat-model · security-reviewer · PASS · 2026-12-04T06:05Z
STRIDE threat model complete, verdict PASS. Unauthenticated /health acceptable as bounded recorded deviation (GET-only, throttle 50/100, access logs, APIG4 suppression, authorizer seam for change 3). HEALTH_FORCE_FAIL test-only by construction. Lambda role least-privilege (logs-only, own log group). Synth gates fail closed. 4 minor findings: TM-01 version-string fingerprint (defer to change 3), TM-02 CDK assertion that deployed env never has HEALTH_FORCE_FAIL, TM-03 smoke-test URL validation (https + us-east-2 execute-api host), TM-04 cost-abuse ceiling (recorded, no dev action).
- Artifacts: openspec/changes/add-platform-baseline/factory/threat-model.md
- Issues: threat-model-1 (minor, technical-designer, deferred to change 3), threat-model-2 (minor, technical-designer), threat-model-3 (minor, technical-designer), threat-model-4 (minor, none)
- Decision: Gate PASS. Proceed to Stage 6 (plan) with delivery-planner, folding TM-02 and TM-03 mitigations into tasks.md.

## 6. plan · delivery-planner · PASS · 2026-12-04T06:25Z
tasks.md written: 20 owner-tagged tasks in 7 groups (devops 14, backend 1, test 3, tech-writer 2). Groups 2+3 marked parallel (disjoint folders; 3.3 needs 2.1). TM-02 → task 3.5, TM-03 → task 4.3, dependency audits → 5.3, full test surface covered, deploy-stage group 7 clearly marked. validate --strict passes (verified by factory). No --checkpoint plan requested.
- Artifacts: openspec/changes/add-platform-baseline/tasks.md
- Issues: none
- Decision: Gate PASS. Proceed to Stage 7 (build). Dispatch order: group 1 (devops 1.1–1.3) → parallel {backend 2.1, devops 3.1–3.2} → devops 3.3–3.5 → devops 4.1–4.3 → devops 5.3. Test-engineer tasks (5.1, 5.2, 5.4) go to Stage 8; tech-writer (6.x) to Stage 10; deploy (7.x) to Stage 11.

## 7. build · devops-engineer · BLOCKED→resolved · 2026-12-04T06:45Z
Group 1: tasks 1.2 (infra/ npm workspace @galaxy/infra, verified) and 1.3 (health contract lints clean, zero findings) DONE and committed on change/add-platform-baseline (55e56b0, 1679cbb). Task 1.1 (root uv workspace) BLOCKED: root pyproject.toml/uv.lock are denied by devops-engineer's edit permissions and belong to backend-developer's allow-list, contradicting the tasks.md owner tag.
- Artifacts: infra/package.json, infra/tsconfig.json, infra/cdk.json, infra/eslint.config.mjs, infra/jest.config.js, infra/bin/galaxy.ts, package.json, package-lock.json
- Issues: build-1 (blocker, factory) — owner-tag/permission conflict on task 1.1
- Decision: Human said no interruptions; factory decides: reassign task 1.1 to backend-developer (scope already allows pyproject.toml/uv.lock; content is design.md §Repo tooling + [tool.uv] package = false). Also have backend commit the untracked planning artifacts (contracts/, docs/, openspec change files) flagged by devops. Dispatch backend {1.1, 2.1} and devops {3.1, 3.2} in parallel (disjoint folders; 3.3 deferred until 2.1 lands).

## 8. build · backend-developer · PASS · 2026-12-04T07:00Z
Tasks 1.1 (root uv workspace: virtual root pyproject.toml, members + dev group; uv lock/sync verified, uv.lock current incl. galaxy-health) and 2.1 (services/health stdlib-only handler per contract; 6 unit tests, 100% line coverage; ruff/mypy --strict clean) DONE. Untracked planning artifacts committed (490ba91); commits 972729d, 3d7e2f6. Checkboxes 1.1, 2.1 ticked.
- Artifacts: pyproject.toml, uv.lock, services/health/**, tasks.md
- Issues: none
- Decision: Gate for 2.1 PASS. 3.3's bundling dependency is satisfied. Wait for devops 3.1/3.2 report before dispatching 3.3–3.5 (same branch, avoid concurrent devops commits).

## 9. build · devops-engineer · ERROR→resumed · 2026-12-04T07:15Z
The 3.1/3.2 devops run ended with a truncated response (error), but repo state verified: 3.1 committed (7c19908) and ticked; 3.2 partially done (constructs + fixtures untracked, unticked).
- Artifacts: infra/lib/aspects.ts, infra/test/aspects.test.ts (committed)
- Issues: none new
- Decision: Resume the same devops session to finish 3.2 (verify, tick, commit) and then continue with 3.3–3.5 (dependency 2.1 now landed). No human escalation needed; truncation is a runtime artifact, not a blocking decision.

## 10. build · devops-engineer · PASS · 2026-12-04T07:40Z
Tasks 3.2–3.5 DONE (commits d88a26d, aaadd2e, 0531bc0, 3733e63): GalaxyHttpApi + GalaxyPythonFunction constructs, build-version + Galaxy-dev-Baseline stack, bin/galaxy.ts wiring (app tags, both aspects, cdk-nag v3, us-east-2 pin), TM-02 guard. 17/17 jest tests pass; synth exits 0 with zero nag findings. Deviation: 3 acknowledged suppressions instead of the design's "exactly one" — APIG4 (intentional), IAM4 (CDK default AWSLambdaBasicExecutionRole managed policy), L1 (cdk-nag wants python3.15; AGENTS.md §5 mandates 3.13).
- Artifacts: infra/lib/constructs/**, infra/lib/build-version.ts, infra/lib/baseline-stack.ts, infra/bin/galaxy.ts, infra/test/**, tasks.md
- Issues: build-1 (minor, factory) — suppression-count deviation; threat-model §3.3 L1 assumption (inline-only role) slightly wrong re IAM4
- Decision: Factory accepts the three written suppressions (IAM4 is a CDK default-role artifact, L1 is mandated by §5); spec requirement is zero *findings*, which holds. Note for Stage 9 security review to re-verify the Lambda role. Proceed to group 4 (4.1–4.3) + task 5.3 audits in one devops dispatch.

## 11. build · devops-engineer · PASS · 2026-12-04T08:00Z
Tasks 4.1–4.3 and 5.3 DONE (commit 4067146 + group commits). workspace-tasks.mjs (discovery, aggregated failures, npm run check exits 0), smoke-test.mjs (contract-validating poll, exit codes, TM-03 URL guard), dependency audits clean (npm audit 0 vulns; pip-audit vs uv.lock clean) recorded in factory/audit-notes.md. One mechanical ruff I001 fix in services/health/tests (flagged, no behavior change).
- Artifacts: scripts/workspace-tasks.mjs, scripts/smoke-test.mjs, package.json, factory/audit-notes.md
- Issues: none
- Decision: BUILD GATE PASS — 13/20 tasks ticked; remaining 7 are exactly the test (5.1, 5.2, 5.4), docs (6.1, 6.2) and deploy (7.1, 7.2) tasks reserved for Stages 8, 10, 11. Proceed to Stage 8 (test) with test-engineer.

## 12. test · test-engineer · dispatched · 2026-12-04T08:01Z
Sent change id, files-changed list and test-engineer tasks 5.1, 5.2, 5.4. Awaiting report.

## 13. test · test-engineer · PASS · 2026-12-04T08:35Z
Tasks 5.1, 5.2, 5.4 done, verdict PASS, no defects. Auto-pickup verified (throwaway workspace, zero config change; failing-workspace scenario re-verified). Schemathesis contract test committed (200 path, non-vacuity proven; 500 path documented as unit-covered). Bonus: 6 committed tests for scripts/smoke-test.mjs. All 17 scenarios traced in factory/test-report.md (15 by named tests, deploy-only ones to tasks 7.1–7.2). npm run check + infra:check exit 0; coverage 100% services/health, 97.4% infra/lib. Note: spec has 11 requirements (not 12 as earlier reported). Commits 8c7ccdf, 9e8470a.
- Artifacts: factory/test-report.md, tests/contract/**, tests/scripts/smoke-test.test.mjs
- Issues: none
- Decision: Gate PASS (full scenario coverage). Proceed to Stage 9: code-reviewer (mode code) and security-reviewer (mode code) in parallel.

## 14. review · code-reviewer + security-reviewer · dispatched · 2026-12-04T08:40Z
Both reviews dispatched in parallel: code-reviewer (contract conformance, §8.5 standards, CDK quality, suppression reasons, tooling robustness) and security-reviewer (threat-model mitigation verification incl. TM-02/TM-03, Lambda role re-check re IAM4, three cdk-nag suppressions).

## 15. review-security · security-reviewer · PASS · 2026-12-04T09:00Z
Security review PASS. All threat-model mitigations verified in code (TM-02 CDK assertion, TM-03 URL guard with tests, throttle 50/100, JSON access logs, GET-only, fixed no-secrets schema). Secrets grep clean; npm audit 0 vulns. Three suppressions sound; AWSLambdaBasicExecutionRole acceptable (logs-only class) with tightening path. 3 minor findings: SR-01 role scoping (devops), SR-02 unpinned uv in Docker fallback (devops), SR-03 L1 suppression aging (technical-designer, roadmap note).
- Artifacts: factory/review-security.md
- Issues: review-security-1/2/3 (minor)
- Decision: Awaiting code-reviewer before the review gate.

## 16. review-code · code-reviewer · PASS · 2026-12-04T09:20Z
Code review PASS, no blockers/majors. All gates re-run green; handler conforms exactly to health.yaml; three suppressions carry written reasons (L1 independently verified); aspects fail closed with negative tests; authorizer seam tested. 8 follow-up findings (3 minor, 5 nits): RC-01 smoke-test numeric env validation (devops), RC-02 handler catch-all 500 for unexpected exceptions (backend), RC-03 wire tests/contract + tests/scripts into root tooling (devops), RC-04..08 nits (devops).
- Artifacts: factory/review-code.md
- Issues: review-code-1/2/3 (minor), RC-04..08 (nits)
- Decision: REVIEW GATE PASS — both reviewers PASS. Minor findings deferred as follow-ups (batched into add-py-common-library, which touches the same conventions). Proceed to Stage 10 (docs) with tech-writer.

## 17. docs · tech-writer · dispatched · 2026-12-04T09:25Z
Sent tasks 6.1 (infra/README, services/health/README, root README tooling section) and 6.2 (deploy-dev runbook + demo script).

## 18. docs · tech-writer · PASS · 2026-12-04T09:45Z
Tasks 6.1, 6.2 DONE. infra/README.md, services/health/README.md, root README.md tooling section (all documented commands executed and passing); docs/runbooks/deploy-dev.md matches design §Migration Plan one-for-one; docs/demo/add-platform-baseline.md demo script; CHANGELOG.md added. Checkboxes ticked, two commits.
- Artifacts: infra/README.md, services/health/README.md, README.md, docs/runbooks/deploy-dev.md, docs/demo/add-platform-baseline.md, CHANGELOG.md
- Issues: none
- Decision: DOCS GATE PASS. Proceed to Stage 11 (deploy) with devops-engineer mode deploy, tasks 7.1–7.2. Deploy will trigger the human permission prompt per §4.4 — expected, not an interruption.

## 19. deploy · devops-engineer · dispatched · 2026-12-04T09:50Z
Sent tasks 7.1 (preflight + first cdk deploy) and 7.2 (smoke, idempotent re-deploy, tags, idle inventory, deploy-report.md). Human permission prompt for cdk deploy is expected.

## 20. deploy · devops-engineer · PASS · 2026-12-04T10:10Z
Galaxy-dev-Baseline deployed to dev (us-east-2). Preflight, infra:check (zero findings) and diff review clean; deploy succeeded; smoke test passed (HTTP 200, status ok, version 6c0e371-dirty); re-deploy reports no changes; all taggable resources tagged project=galaxy/env=dev/component=baseline; idle inventory per-request/per-event only. Endpoint: https://8f2fqw6wx6.execute-api.us-east-2.amazonaws.com/health. Tasks 7.1/7.2 ticked, committed.
- Artifacts: factory/deploy-report.md, infra/cdk-outputs.dev.json
- Issues: none
- Decision: DEPLOY GATE PASS. All 20 tasks ticked. DoD §8.7 items 1–6 satisfied. Proceed to Stage 12 (archive).

## 21. archive · factory · PASS · 2026-12-04T10:30Z
Archived add-platform-baseline: all 4 artifacts done, 20/20 tasks, test-report/review-code/review-security all PASS (archive guidance satisfied). Delta spec synced to main: openspec/specs/platform-baseline/spec.md created (11 requirements, 17 scenarios; validate --specs passes). Change moved to openspec/changes/archive/2026-12-04-add-platform-baseline. Roadmap row 1 set to done.
- Artifacts: openspec/specs/platform-baseline/spec.md, openspec/changes/archive/2026-12-04-add-platform-baseline/
- Issues: none
- Decision: Change 1 DONE. Deploy cleanup decision (factory, per human's no-interruption instruction): KEEP the dev environment — it is the deploy target for changes 2–4 and costs $0/hour idle (per-request/per-event resources only). Open follow-ups carried forward: SR-01 (Lambda role scoping), SR-02 (pin uv in Docker fallback), SR-03 (L1 suppression aging), RC-01 (smoke-test env validation), RC-02 (handler catch-all 500), RC-03 (wire tests/contract + tests/scripts into root tooling), RC-04..08 (nits), TM-01 (version-string exposure revisit in add-identity-access) — batched into add-py-common-library where they touch the same conventions. Next: change 2, add-py-common-library, Stage 2 (requirements).