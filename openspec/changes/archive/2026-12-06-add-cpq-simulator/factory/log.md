# Factory log: add-cpq-simulator

Initiative: order-walking-skeleton (change 3 of 9).

| ts (UTC) | stage | agent | action | result |
|---|---|---|---|---|
| 2026-12-06 | requirements | product-analyst | dispatched | PASS - proposal + 8 ADDED requirements (~25 scenarios), validate --strict green, decisions m-0162/m-0163 |
| 2026-12-06 | hld | solution-architect | dispatched | PASS - HLD + ADR-0008 (simulator pattern), m-0162/m-0163 confirmed, validate green |
| 2026-12-06 | lld | technical-designer | dispatched | PASS - detailed design + cpq.yaml contract (Redocly clean), m-0139/m-0166 answered, m-0170 posted, validate green |
| 2026-12-06 | threat-model | security-reviewer | dispatched | PASS - STRIDE T-1..T-17, 3 minors (TM-CPQ-01/02/03) posted to owners, validate green |
| 2026-12-06 | plan | delivery-planner | dispatched | PASS - 9 groups, 24 tasks, 27 scenarios + all threat-model rows mapped, m-0177 posted, validate green |
| 2026-12-06 | docs | tech-writer | group 8 (8.1-8.3) | PASS - READMEs, demo script, runbook §3h/§5, CHANGELOG, 6f8efdb |
| 2026-12-06 | build | backend-developer | groups 1-5 (14/15) | CHANGES_REQUESTED - 1.1 blocked: contract ChannelConfig missing additionalProperties:false (m-0179, technical-designer); 205 unit tests, threat minors done |
| 2026-12-06 | lld | technical-designer | 1.1 contract fix (ce6c550) | PASS - ChannelConfig additionalProperties:false, m-0173/m-0179 answered |
| 2026-12-06 | docs | tech-writer | README restore (9d4d6d7) + ruff fix | PASS - 305-line README, m-0190 ruff fixed |
| 2026-12-06 | build | devops-engineer | group 6 (6.1-6.3) | PASS - 3 stacks, infra:check cdk-nag clean; GAP: seed lambda_handler missing (m-0192, backend-developer) |
| 2026-12-06 | build | backend-developer | seed lambda_handler (e5aa6af) | PASS - CFN onEvent handler, 184 tests, m-0192 resolved |
| 2026-12-06 | test | test-engineer | group 7 (7.1-7.4, 7.6, 7.7) | CHANGES_REQUESTED - TEST-CPQ-1 (fields= drops identity, major) + TEST-CPQ-2 (failureRate 500, minor), both backend-developer; coverage 94.6%/92.1% |
| 2026-12-06 | test | test-engineer | confirm TEST-CPQ-1/2 (630b289) | PASS - contract 13/13, no regression, coverage 94.7%/92.1%, verdict PASS |
| 2026-12-06 | review-security | security-reviewer | dispatched | PASS - all §8.6 + threat-model mitigations verified, 1 minor (SEC-CPQ-01, non-blocking) |
| 2026-12-06 | review-code | code-reviewer | dispatched | CHANGES_REQUESTED - RC-1 major (ScanIndexForward inverted, filtered submissions oldest-first) + RC-2/3 minors (backend), RC-4 nit (devops) |
| 2026-12-06 | build | devops-engineer | RC-4 fix (e667f7e) | PASS - seed IAM narrowed to GetItem+PutItem |
| 2026-12-06 | build | backend-developer | RC-1/2/3 fixes (4933b96, 9e4d8b3, 4356168) | PASS - ScanIndexForward inverted, bodies projected, 503 mapping; 231 unit + 13 contract + 36 security |
| 2026-12-06 | review-code | code-reviewer | re-verify (1264a80) | PASS - RC-1/2/3/4 resolved, verdict PASS |
| 2026-12-06 | deploy | devops-engineer | 9.1 done, 9.2 blocked | CHANGES_REQUESTED - deploy-1 blocker: get_token_provider returns callable not bearer string -> stub 401 (m-0239, backend-developer); stacks deployed nag-clean |
| 2026-12-06 | build | backend-developer | deploy-1 token wiring fix (f3fbb34) | PASS - request-time token wrapper, regression tests, 208 pass |
| 2026-12-06 | deploy | devops-engineer | 9.1+9.2 | PASS - redeployed with token fix, full smoke green, cdk diff 0, deploy-report updated |
| 2026-12-06 | test | test-engineer | task 7.5 real-AWS (1e4217e) | PASS - 13/13 green, 3 consecutive runs |
| 2026-12-06 | archive | factory | DoD check | PASS - all tasks ticked, 27 scenarios, coverage 94.7%/92.1%, reviews PASS, docs done, deployed+smoke, validate green |
