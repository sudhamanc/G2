# Factory log: add-integration-hub

## 0. intake · factory · 2026-12-07T09:15Z
Restarted per human decision (was cancelled). Proposal + specs exist (ad0ce3e); design not started. Resuming at Stage 3 (HLD).

## 1. hld · solution-architect · PASS · 2026-12-07T10:25Z
HLD delivered (design.md, 875 lines): GALAXY_HUB_SEAM contract fixed by the delivered inventory-sync adapter (ADR-0011: invoke/poll wire shapes, stub-vs-http semantics, signed completion delivery, callbackId extension) — unblocks add-inventory-sync dispatch (m-0345 answered; seam flip = migration step 4). Completion routing ADR-0012. Registry, 4 transports, JSONata mappings, SSRF transport, rate limit, health, onboarding backend, CDK plan, NFRs. validate --strict passes.
- Issues: ADR numbers 0011/0012 collide with the merge-time plan (party-account keeps 0011; inventory-sync planned 0012). Merge-time renumber to be finalized across branches at merge.
- Decision: HLD gate met. Proceed to LLD (technical-designer).

## 2. lld · technical-designer · PASS · 2026-12-07T11:45Z
LLD delivered: contracts/openapi/integration-hub.yaml (2800 lines: TMF630 management API + GALAXY_HUB_SEAM invoke/poll pinned to the delivered inventory-sync adapter per ADR-0011 + signed callback receiver with HMAC + replay window; Redocly clean) and design.md ## Detailed design (~900 lines) answering all seven HLD question groups: DSQL/DynamoDB/S3 data model + OCC, 12-step invoke pipeline + 4 transports with error-classification predicate, jsonata-python decision, SSRF pinning, callback correlation/race-close/sweeper/durable-completion per ADR-0012, CDK layout, IAM, error model, test plan. No AsyncAPI (hub emits no bus events, confirmed). openspec --strict passes.
- Decision: LLD gate met. Proceed to threat model (security-reviewer).

## 3. threat-model · security-reviewer · CHANGES_REQUESTED · 2026-12-07T12:05Z
Threat model delivered (factory/threat-model.md): 28 TM-IH threats across 7 trust boundaries. SSRF pinning, exactly-once callbacks, secret handling, JSONata sandbox verified sufficient. Two majors owned by technical-designer: F-01 management reads auth-only (customer PMs can read internal registry config incl. secret ARNs — needs Cedar read gate or audience restriction); F-02 queue transport has no IAM grants + no destination validation (unbounded exfiltration target — apply D12 pattern). Six minors: F-03 SSRF residuals (6to4, userinfo, pooling), F-04 OAuth token-endpoint origin, F-05 OpenAPI upload hardening, F-06 callbackId rule, F-07 API Gateway throttling, F-08 test-call audit. Board threads m-0307..m-0314 posted.
- Decision: send all eight findings to technical-designer (design fixes), then re-run the threat model (cycle 1 of max 2).

## 4. lld threat-model fixes · technical-designer · PASS · 2026-12-07T12:15Z
All eight findings closed (e3cd85d): F-01 Cedar read gates (viewIntegrationSystem/viewMapping, integrationEngineer+admin, not customerProjectManager); F-02 queue destination save-time validated (galaxy-* ARN pattern, scoped grants); F-03 SSRF residuals (2002::/16 deny, userinfo reject, 443-only, fresh resolve+pin); F-04 OAuth endpoint pinning (+ new callback.tokenUrl); F-05 upload guards + nosniff; F-06 callbackId durable-only; F-07 API Gateway throttling §8.5; F-08 test-call audit. Redocly clean, openspec --strict passes. Threads m-0307..m-0314 answered (m-0315..m-0322), decision m-0323 posted.
- Decision: re-run the threat model (cycle 1 of max 2) to verify the fixes.

## 5. threat-model re-run · security-reviewer · PASS · 2026-12-07T12:25Z
All eight cycle-1 findings verified genuinely fixed in design.md + contract @ e3cd85d (20c7df0), each with line citations. Ruled ACCEPT on the three m-0323 challengeable choices (Cedar read gate, ARN-only queue destinations, ignore-vs-400 for http-mode callbackId). All eight threads verified + resolved (m-0324..m-0331). Implementation carry-forwards pinned by §10 traceability hooks (backend: SSRF hardening, upload guards, queue validation; devops: §8.5 throttling).
- Decision: threat-model gate PASS. Proceed to plan (delivery-planner). No --checkpoint plan requested, so continue automatically.

## 6. plan · delivery-planner · PASS · 2026-12-07T12:35Z
tasks.md written (7fe691c): 34 owner-tagged tasks in 10 dependency-ordered groups. backend-developer 19 (groups 1-6: contracts/scaffolding, data, domain logic, management API, seam, integration/stub target), devops 6 (group 7 infra parallel + group 10 deploy), test-engineer 6 (group 8), tech-writer 3 (group 9 parallel). All 43 spec scenarios traced (task 8.5); all eight threat-model carry-forwards F-01..F-08 explicit tasks pinned to §10 hooks. Inventory-sync seam flip (D16) = task 10.3, factory-scheduled, gated on add-inventory-sync merging. openspec --strict passes. Plan decision m-0333 posted.
- Decision: plan gate met (no --checkpoint plan requested). Proceed to build group 1 (contracts and scaffolding, backend).

## 7. build groups 1-2 · backend-developer · PASS · 2026-12-07T13:15Z
Groups 1-2 complete: contract Redocly-clean (seam shapes match hub_adapter.py, F-01..F-08 mirrors, Idempotency-Key on five creation commands, closed PATCH allow-list); services/integration-hub uv workspace member, design §3 skeleton, jsonata-python==0.7.2 pinned + D1012/D2015 guardrails proven; five DSQL migrations + seven async indexes, repository work functions (activation-serialization + parameter-binding proofs), DynamoDB correlation/rate-limit layer (moto-proven exactly-once). 59 integration-hub tests + 209 cpq tests pass. m-0217 CPQ correlation-id fix landed (88096a3).
- Issues: build-1 minor (technical-designer) — m-0336 contract doc drift (patch description allow-list missing "queue"; schema correct). Non-blocking; batch to archive prep.
- Decision: dispatch backend groups 3-6 (domain logic, management API, seam, integration/stub). Check group 7 (devops infra) feasibility — task 7.2 hub_caller seed imports the inventory-sync stack file absent on this branch.

## 8. build group 7 (infra) · devops-engineer · CHANGES_REQUESTED (cross-agent sequencing) · 2026-12-07T14:25Z
Group 7 built, infra scope fully green (eslint, tsc, 210 jest, full cdk synth nag-clean): 7.1 (four Cedar actions + integrationEngineer group/grant, reads NOT to customerProjectManager — F-01) f2d813a; 7.2 (IntegrationHub stack — F-07 per-route throttling via new routeThrottles prop, router/health/delivery Lambdas + two 1-min Scheduler rules, correlation/rate-limit tables, OpenAPI bucket, migrations CR, F-02-scoped galaxy-* queue grants) a53018f+9740845, hub_caller seed deferred (D16); 7.3 (IntegrationHubStub stack + gated jest) dcfa5e1.
- Issues: build-1 major (backend) — 7.3 cannot wire/verify until backend task 6.1 creates services/integration-hub-stub (outside devops scope); sequence after 6.1 lands. build-2 minor (backend) — infra:check red only on backend in-progress services/ ruff (transient). m-0338 challenge (technical-designer) — design §8.2 delivery-sweeper IAM omits the DSQL grant §4.4 requires to resolve hub_caller; devops already granted it in the stack (smaller change), design needs reconciliation.
- Decision: 7.3 wiring + infra:check re-run deferred until backend groups 3-6 land (backend is on them now). Dispatch technical-designer for m-0338 design §8.2 reconciliation.

## 9. lld m-0338 + m-0336 · technical-designer · PASS · 2026-12-07T14:35Z
m-0338 reconciled (cb4c075): §8.2 delivery-sweeper IAM row now lists the shipped cluster-scoped DSQL read grant (dsql:DbConnect + dsql:DbConnectAdmin, ICA-12) to resolve the caller hub_caller row per §4.4; §4.4 + §8.4 text updated (incl. delivered GALAXY_DSQL_HOST/REGION/USER env naming). Took the devops route (DSQL grant) over the correlation-row alternative (would change the §2.2 data model backend built in 2.3). m-0336 contract prose drift fixed (2903627): "queue" added to the patch allow-list enumeration; Redocly clean. openspec --strict passes.
- Issues: lld-1 major (devops) — m-0343 red-flag: DeliverySweeperFunction missing GALAXY_DSQL_HOST/REGION/USER env + stack handler strings integration_hub.health.handler/delivery.handler do not match the modules health_sweeper_handler/delivery_sweeper_handler.
- Decision: m-0343 (env vars + handler strings) batches into ONE devops pass after backend groups 3-6 land (handler names final, task 6.1 exists for 7.3 wiring, backend lint clean for infra:check). Awaiting backend.

## 10. build groups 3-6 · backend-developer · PASS · 2026-12-07T14:45Z
Backend build complete: group 3 SSRF resolve-validate-pin transport (F-03 hardening) + error classification + JSONata engine (D1012/D1011/D2015); group 4 management API (F-01 Cedar read gates, registry, mappings lifecycle, onboarding F-05/F-08); group 5 seam (12-step invoke pipeline, D5 idempotency, F-06 callbackId durable-only, four transports, signed receiver, delivery sweeper + durable primitive, poll, health); group 6 D15 stub target + local e2e. 264 tests pass, ruff + mypy --strict clean on both packages. m-0343 item 2 fixed (handler aliases 3c4464f).
- Issues: build-1 minor (devops) — m-0343 item 1: DeliverySweeperFunction needs GALAXY_DSQL_HOST/REGION/USER env (delivery.py resolves hub_caller via default provider per §4.4).
- Decision: task 6.1 landed (services/integration-hub-stub exists) + backend lint clean. Dispatch devops batched pass (m-0343 env + 7.3 stub wiring + infra:check) and test-engineer group 8 local work in parallel (infra/ vs tests/, no overlap).

## 11. build group 7 completion (batched) · devops-engineer · PASS · 2026-12-07T14:55Z
Deferred group-7 items done (454caeb): m-0343 item 1 — DeliverySweeperFunction now carries GALAXY_DSQL_HOST/REGION/USER (design §8.4) with a jest regression test; task 7.3 — Galaxy-dev-IntegrationHubStub wired into bin/galaxy.ts (hubApiEndpoint = hub apiEndpoint, deploy order IntegrationHub -> IntegrationHubStub), gated jest auto-activated 6/6, justified SMG4 acknowledgment on the stub callback secret; full npm run infra:check green end to end (24 workspaces, cdk synth nag-clean across all 12 stacks). No deploy (aws-toolkit expired).
- Decision: BUILD STAGE COMPLETE (groups 1-7 all PASS). test-engineer group 8 (local) in flight; then review (stage 9), docs (stage 10), deploy (stage 11, AWS-blocked).

## 12. test (group 8 local) · test-engineer · CHANGES_REQUESTED · 2026-12-07T15:05Z
Local test hardening done (e9ad723, 938ed51): contract (Schemathesis 19 ops + shape tests), security (38 tests F-01..F-08 + TM-IH-03/25), local integration (15 vs stub + moto), 43/43 traceability, 86% coverage. Suites green: contract 63/10 xfail, security 121, integration 15, services 264, ruff + mypy clean. Task 8.4 (real-AWS) pending-AWS.
- Issues: 5 defects, all backend-developer, pinned as strict-xfail proof tests (board m-0349/m-0350/m-0351): IH-01 BLOCKER (py-common assert_no_secrets matches the secret: segment of a Secrets Manager ARN -> 500 on every create/patch with a secretArn; fix: exempt ARN strings); IH-02 MAJOR (mappings.compile_expression catches only JException, raw KeyError -> 500 not 400; fix: broaden except); IH-03/04/05 MINOR (router list filters not validated: enum, limit max 1000, systemId minLength).
- Decision: dispatch backend-developer to fix IH-01..IH-05 (flip the xfail proof tests), then re-run test-engineer (build<->test cycle 1 of max 3).

## 13. build (test-cycle-1 fixes) · backend-developer · PASS · 2026-12-07T15:15Z
All five defects fixed + strict-xfail flipped: IH-01 (490b7a4) py-common assert_no_secrets exempts well-formed AWS ARNs from the secret=value pattern only (guard not weakened, unit-tested both directions); IH-02 (0f4c301) mappings compile boundary maps every parse-time error incl. raw KeyError to 400; IH-03/04/05 (9c20c32) router validates contract enums + limit max 1000 + systemId/id minLength; 78ff8c5 flipped the six xfail decorators (ten cases). Suites green: contract 329/0 xfail, security 121, integration 15, service units 268, py-common 163; ruff + mypy --strict clean on touched modules. Threads m-0349/m-0350/m-0351 answered; review-request m-0356 to test-engineer.
- Decision: re-run test-engineer (regression, build<->test cycle 1 of max 3) to verify the fixes in-thread.

## 14. test regression re-run · test-engineer · PASS · 2026-12-07T15:25Z
Regression re-test PASS (6c6b1df): all five defect fixes (IH-01..IH-05) genuine, nothing broke; six strict-xfail decorators removed, ten pinned cases assert fixed behaviour (contract 73/0 xfail); all local suites green (contract dir 329/1, security 121/2 cloud, integration 15, service units 268, stub 8, py-common 163); ruff + mypy --strict clean on touched files; coverage integration_hub 85%, galaxy_common.secrets 94%. m-0356 risky spots verified — ARN exemption does not weaken the guard. Build<->test loop closes on cycle 1 of 3.
- Issues: test-1 minor (security-reviewer) — IH-06-obs (non-blocking): a string both a well-formed ARN and carrying password=/token= KV in the resource segment now passes the backstop, but API-unreachable (registry _check_secret_arn + _check_inline_secrets reject first; no events D13). For security-reviewer awareness in the review stage.
- Decision: TEST STAGE gate met. Proceed to review (code-reviewer + security-reviewer in parallel); carry IH-06-obs to security-reviewer.
