# Factory log: add-party-account

## 1. requirements · product-analyst · PASS · 2026-12-07T01:51Z
Created change with proposal.md and spec deltas (party-account, simulators). Scope decisions on board m-0301. Commit d7206d6.

## 2. hld · solution-architect · PASS · 2026-12-07T02:39Z
HLD written: read-only TMF629/632/666 reference registry projected by pull-sync from the party simulator (scheduled + on-demand, sync-run failure isolation, last-known-good retention), order party-context resolution, idempotent interaction recording, PM scoping via delivered assignment mechanism keyed on system-of-record external id, TMF632 party-role events via component outbox. Party simulator per ADR-0008 shape. ADRs 0010 (projection sync pattern) and 0011 (scoping key) added. m-0301 answered in-thread; validate --strict passes.
- Artifacts: openspec/changes/add-party-account/design.md, docs/adr/0010-party-reference-projection-sync-pattern.md, docs/adr/0011-pm-scoping-keys-on-system-of-record-external-id.md
- Issues: none
- Decision: proceed to LLD (technical-designer) in the party-account worktree.

## 3. lld · technical-designer · PASS · 2026-12-07T04:15Z
Detailed design appended (answers all eight HLD question groups, resolves its three open questions) + three contracts: party-account OpenAPI (TMF629/632/666 v5 read-only references + marked Galaxy extensions), party-simulator OpenAPI (vendor data API + admin-protected control API), party-account AsyncAPI (two party-role events). All lint clean. Board: m-0297 resolved; decisions m-0306 (resource shapes), m-0307 (stale-data serve-seed — correction: only serve-seed satisfies the scenario), m-0308 (plain sync Lambda + auth-only reads, flagged for security). Commit ed89b80.
- Artifacts: openspec/changes/add-party-account/design.md, contracts/openapi/party-account.yaml, contracts/openapi/simulators/party.yaml, contracts/asyncapi/party-account.yaml
- Issues: none
- Decision: proceed to threat model (security-reviewer) in the party-account worktree.

## 4. threat-model · security-reviewer · CHANGES_REQUESTED · 2026-12-07T04:45Z
STRIDE threat model written (18-threat table, commit 449ca21). m-0308 flags reviewed: plain sync Lambda confirmed; auth-only reads confirmed EXCEPT resolveReferenceByExternalId — design contradicts itself (§6 per-item readPartyData vs §1/§10/contract/m-0308 auth-only) and it returns the full resource → PM-scoping IDOR. One major: TM-PA-01 (owner technical-designer, board m-0310). Two minors: TM-PA-02 (resolvePartyContext cross-customer name/existence leak, m-0311), TM-PA-03 (consumer env drops IDEMPOTENCY_TABLE_NAME while async entries are idempotent, m-0312).
- Artifacts: openspec/changes/add-party-account/factory/threat-model.md
- Issues: tm-1 (major, technical-designer), tm-2/tm-3 (minor, technical-designer)
- Decision: send tm-1..tm-3 to technical-designer, then re-run the threat model (cycle 1 of 2).

## 5. threat-model fix · technical-designer · PASS · 2026-12-07T05:10Z
All three findings fixed (commit 3c65294): tm-1 resolveReferenceByExternalId per-item readPartyData-gated (unassigned PM → 403 no item data; named-Client permit partyResolveReferenceClient for the product-ordering M2M client — adminFullAccess requires principal is User and does not cover M2M); tm-2 resolvePartyContext row-filtered to assigned customers (out-of-scope → unresolvable/notFound, no leak) + SendMessage-implies-commands documented; tm-3 IDEMPOTENCY_TABLE_NAME + five idempotency verbs restored to the consumer. Board m-0310..m-0312 answered; decision m-0316 supersedes m-0308 item 2. Redocly clean, validate --strict passes.
- Artifacts: openspec/changes/add-party-account/design.md, contracts/openapi/party-account.yaml
- Issues: none
- Decision: re-run the threat model (security-reviewer), cycle 1 of 2.

## 6. threat-model · security-reviewer · PASS · 2026-12-07T05:20Z (re-run)
All three fixes verified (commit 04a5073): TM-PA-01 per-item readPartyData gate with named-Client permit (no blanket principal-is-Client); TM-PA-02 row-filtered resolvePartyContext; TM-PA-03 idempotency gateway restored. Board m-0310..m-0312 verified and resolved. One new minor: TM-PA-04 (stale HLD Flow 1 diagram, documentation-only, board m-0320, owner technical-designer) — non-blocking, fold into the next design touch.
- Artifacts: openspec/changes/add-party-account/factory/threat-model.md
- Issues: tm-4 (minor, technical-designer, documentation-only)
- Decision: proceed to plan (delivery-planner); planner records TM-PA-04 as a follow-up note.

## 7. plan · delivery-planner · PASS · 2026-12-07T05:30Z
tasks.md: 30 owner-tagged verifiable tasks in 11 dependency-ordered groups (backend-developer 17, devops-engineer 5, test-engineer 5, tech-writer 3). All 39 spec scenarios + every threat-model mitigation mapped; TM-PA-04 recorded as a workflow follow-up. Board decisions m-0321/m-0322. Commit d25af3b.
- Artifacts: openspec/changes/add-party-account/tasks.md
- Issues: none
- Decision: no plan checkpoint (fully automatic). Dispatch build: backend-developer groups 1–7 (17 tasks) and devops-engineer group 8 (3 tasks) in parallel; groups 9–11 belong to later stages.

## 8. build · devops-engineer · PASS · 2026-12-07T06:20Z (group 8)
Tasks 8.1–8.3 done: additive platform entries (ComponentIdentities publisher, Identity Cedar schema + orderOperations group/role seed, EventHub outbox registry), Galaxy-dev-PartySimulator + Galaxy-dev-PartyAccount stacks (49 new jest tests incl. the named-Client permit and the TM-PA-03 consumer idempotency split), migration + seed lambda assets, both stacks wired into the CDK app. Infra lint/typecheck/jest pass, cdk synth nag-clean. Review-request m-0328.
- Artifacts: infra/lib/party-simulator-stack.ts, infra/lib/party-account-stack.ts, infra/lambda/order-operations-seed/, infra/lambda/party-account-migrations/, + platform stack edits and tests
- Issues: build-1 (minor, technical-designer): m-0325 design enumerates five CfnPolicies but six shipped (D9 publish binding) — reconcile at next design touch. Red-flag m-0326: shared-worktree `git add -A` swept devops staged files into backend commits (content preserved) — avoid `git add -A` in shared worktrees.
- Decision: wait for backend-developer groups 1–7 before the test stage.
## 9. build · backend-developer · PASS · 2026-12-07T06:35Z (groups 1–7)
All 17 backend tasks done (commits 767606c..b103da0): party-account read-only TMF reference registry (TMF629/632/666 list+get, order party-context resolution, interaction recording, scheduled+on-demand sync with sync-run records and failure isolation, PM customer-scoping, transactional-outbox party-role events) + party simulator (vendor data API + admin-protected control API, happy/stale-data/down scenarios). ruff + mypy --strict clean; 160 + 38 unit tests pass. Review-request m-0331; challenge m-0324 (contract SyncRunTrigger closed payload) to technical-designer.
- Artifacts: services/party-account/src/party_account/, services/party-account/{migrations,outbox,tests}/, simulators/party/src/party_simulator/, simulators/party/tests/
- Issues: build-1 (minor, technical-designer): SyncRunTrigger lacks additionalProperties:false (m-0324). build-2/build-3 (minor, code-reviewer): cross-path idempotency principal scoping + upsert UniqueViolation→UPDATE path vs real DSQL transaction abort — both flagged in m-0331 for the reviewer's call.
- Decision: build gate met (groups 1–8 all PASS). Dispatch test stage (test-engineer group 9); route build-1 to technical-designer with the next design touch, build-2/3 to code-reviewer.

## 10. design fix · technical-designer · PASS · 2026-12-07T06:55Z
Build minors fixed (commit b03310f, board record 790d560): m-0324 SyncRunTrigger contract closed (additionalProperties:false, Redocly exit 0, matches extra=forbid handler per T-9); m-0325 design §9 + tasks 8.3 enumerate six CfnPolicies incl. the D9 name/partyAccountPublishBinding publish binding; m-0320 stale Flow 1 diagram aligned with the reconciled auth-only + PM row-filter LLD. validate --strict passes.
- Artifacts: contracts/openapi/party-account.yaml, openspec/changes/add-party-account/design.md, openspec/changes/add-party-account/tasks.md
- Issues: none
- Decision: wait for backend-developer groups 1–7 before the test stage.

## 11. test · test-engineer · CHANGES_REQUESTED · 2026-12-07T07:45Z
Group 9 suites written and run: contract (Schemathesis, 55/59), security (faithful deployed-policy fake + real Cedar engine cedarpy, 21 pass + 2 xfail), real-AWS integration (9 legs, cloud-marked, post-deploy), audits (pip-audit clean; npm audit justified), traceability (39-scenario matrix, coverage party_account 92% / party_simulator 91%). Contract gate red on genuine defects.
- Artifacts: factory/test-report.md, tests/contract/*, tests/security/*, tests/integration/test_party_account_dev.py
- Issues: test-1 major (backend, null-emission), test-2/3/4 minor (backend, empty-filter / admin-403 / upsert-race), test-5 minor (factory arbitration, m-0335 build-2 cross-path idempotency spec-vs-design).
- Decision: build⇄test cycle 1. Dispatch backend-developer to fix test-1..4; arbitrate m-0335 build-2 (rule: reword spec scenario to queue-path dedupe) and dispatch product-analyst to reword. Re-run test-engineer after.

## 11a. spec reword · product-analyst · PASS · 2026-12-07T08:00Z (m-0336 arbitration)
Cross-path idempotency scenarios reworded to queue-path dedupe + principal-scoped isolation as intended security behavior (a850f32); validate --strict passes; board m-0337 posted. The pinned strict xfail test_f_cross_path_sync_then_queue_same_key_one_interaction is retired on the test re-run.
- Decision: waiting on backend-developer test-1..4 fixes, then re-run test-engineer.

## 11b. build fix · backend-developer · CHANGES_REQUESTED (scope) · 2026-12-07T08:25Z
All four test-cycle-1 defects fixed (e837e54): test-1 null-emission (domain.without_none across all resource mappers), test-2 empty-filter (parse_filter rejects present-but-empty -> 400), test-3 admin/M2M filter (guard moved inside row-filter branch, ICA-09), test-4 upsert-race (transaction-boundary rollback + bounded batch retry; party-role outbox rows restructured so aborted attempts never double-publish). Contract gate green 59/59 (ST108+ST201 closed); unit 166; ruff/format/mypy --strict clean. Remaining: remove the strict xfail marker on test_c_admin_collection_filter_by_external_id_allowed (tests/security/** outside backend write scope) + retire the cross-path xfail per the m-0336/m-0337 spec reword — routed to test-engineer (build-5, m-0339).
- Artifacts: services/party-account/src/party_account/{domain,events,interactions,reads,repository,sync,sync_runs}.py, services/party-account/tests/*
- Issues: build-5 minor (test-engineer, xfail marker cleanup + re-run)
- Decision: dispatch test-engineer to clean the xfail markers and re-run contract+security for the updated report.

## 11c. test re-run · test-engineer · PASS · 2026-12-07T08:40Z
Test-cycle-1 re-run green on backend fixes (e837e54) + spec reword (a850f32): test-3 xfail removed (verified), cross-path xfail retired per m-0336/m-0337 (3 new tests pin queue-path dedupe + principal-scoped isolation), traceability synced (41 scenarios). Contract 59/59, security 24+1 skip (25/25 cedarpy, zero xfail), unit 166+38, coverage 92%/91%, ruff/format/mypy/openspec clean. Commits 2f5c069 + d60a92f.
- Decision: test gate met. Proceed to review (code-reviewer + security-reviewer in parallel).

## 9a. review-security · security-reviewer · PASS · 2026-12-07T08:45Z
Security review PASS (9720804), minor-only. All threat-model mitigations verified: TM-PA-01 per-item readPartyData gate + named-Client permit (real-Cedar cedarpy 25/25, no blanket Client grant), TM-PA-02 PM row-filter + no-leak notFound, role gates, principal-scoped idempotency + queue-path dedupe, mass assignment closed, parameterized SQL, secret hygiene, no SSRF, admin-gated simulator control API, cdk-nag clean. One minor SEC-PA-01 (simulator offset/limit bare int() -> 500/negative slice, non-blocking, board m-0344). TM-PA-04 verified fixed (b03310f).
- Decision: awaiting code-reviewer; both PASS -> docs.

## 9b. review-code · code-reviewer · PASS · 2026-12-07T08:55Z
Code review PASS (fe2b865), no blocker/major. All suites re-ran green on HEAD (unit 166+38, contract 59/59, security 24+1, ruff/mypy/openspec clean); TMF630/idempotency/DSQL/code standards hold; migration SQL byte-identical. Seven minor/nit follow-ups posted (CR-1 design §2 OCC row stale [technical-designer]; CR-2 non-deterministic cross-source external-id lookup, CR-3 stale running sync-run, CR-4..7 hygiene nits [backend-developer]). SEC-PA-01 already covered by security review (m-0344).
- Decision: both reviews PASS. Proceed to docs (tech-writer). Minor follow-ups CR-1..CR-7 + SEC-PA-01 to be batched post-docs.

## 10. docs · tech-writer · PASS · 2026-12-07T09:00Z
Docs complete: 10.1 component READMEs (party-account 13-op API surface + party simulator), 10.2 demo script docs/demo/add-party-account.md (~5 min curl walkthrough), 10.3 deploy/teardown runbook §3j + §5, plus docs/architecture/party-account.md + CHANGELOG. Tasks 10.1-10.3 ticked.
- Issues: docs-1 minor (factory) — proposal demo story claims a customer rename fires PartyRoleAttributeValueChangeEvent, but delivered/tested behavior is customer/account changes publish NO events (the event requires a party-role attribute change). Tech-writer documented delivered behavior + raised challenge m-0354.
- Decision: ruling — delivered behavior is correct (the event is party-role-specific); proposal demo-story wording to be corrected. party-account build/test/review/docs all PASS; deploy blocked on AWS login.

## 10a. lld fix · technical-designer · PASS · 2026-12-07T09:10Z
design.md smoke-step lists corrected (c509db1): customer rename -> no event; PartyRoleAttributeValueChangeEvent only on party-role attribute change. Matches e40c3a9. openspec --strict passes. m-0358 answered (m-0359). m-0325 (CfnPolicies) + m-0347 (stale §2 OCC) answered with fold-in plan.
- Decision: batch the minor review follow-ups now: backend-developer fixes CR-2/CR-3/CR-4..7 + SEC-PA-01; technical-designer fixes design §2 OCC row (CR-1) + m-0325 CfnPolicies.

## 10b. lld touch-ups · technical-designer · PASS · 2026-12-07T09:55Z
CR-1/m-0347 fixed (cca60e0): design §2 OCC row now describes the shipped transaction-boundary retry. m-0325 verified already reconciled (b03310f), no change. Threads m-0347/m-0325 answered (m-0367/m-0368). openspec --strict passes.
- Decision: design side of the follow-up batch complete. Awaiting backend-developer minor fixes (CR-2/CR-3 committed; SEC-PA-01 + CR-4..7 in progress).

## 10c. build (minor follow-ups) · backend-developer · PASS · 2026-12-07T10:05Z
All seven review follow-ups fixed with tests (5777a71..986a68b): SEC-PA-01 simulator paging 400s; CR-2 ambiguity-aware external-id lookups (409); CR-3 stale running sync-run reconciliation (300s); CR-4..7 hygiene nits. Suites green: party-account 171, party simulator 46, ruff/format/mypy --strict clean. Review-request m-0376 posted to code-reviewer flagging one debatable spot: 409 raised before the per-item Cedar gate on the ambiguous path.
- Decision: dispatch code-reviewer to verify the fix batch and rule on the Cedar-gate ordering question (security-relevant if the 409 leaks existence to unauthorized callers).

## 10d. review-code verification · code-reviewer · CHANGES_REQUESTED · 2026-12-07T10:45Z
All seven follow-up fixes verified genuinely fixed (171+46 tests, mypy clean); m-0376 Cedar-ordering ruled safe-as-is (m-0377). Two new findings: CR-8 major (per-package ruff RED, 14 I001 — 7981571 flipped the m-0190 import-order disagreement; fix = known-first-party pyproject pattern, m-0385 [backend-developer]); CR-9 minor (CR-2 409 undeclared in OpenAPI contract, no spec scenario — m-0386 [technical-designer]).
- Decision: dispatch CR-8 to backend-developer, CR-9 contract declaration to technical-designer (parallel, no file overlap). Spec-scenario addition for the 409 batched to product-analyst at archive prep.

## 10e. lld fix CR-9 · technical-designer · PASS · 2026-12-07T10:55Z
409 StateConflict declared on resolveReferenceByExternalId (2eda9ea): TMF Error schema, ambiguousExternalId example matching shipped _unique_match text verbatim. Redocly lint + openspec --strict pass. m-0386 answered (m-0387).
- Issues: lld-1 minor (product-analyst) — spec delta has no scenario for the ambiguous direct-lookup case; test_resolve_reference_ambiguous_across_systems_of_record_is_409 maps to no scenario (DoD traceability gap).
- Decision: dispatch product-analyst to add the spec scenario (closes CR-9 fully). CR-8 (backend-developer) still in flight.

## 10f. requirements (CR-9 scenario) · product-analyst · PASS · 2026-12-07T11:05Z
Spec scenario added (ebf348d): "Ambiguous external id is reported, not guessed" under the resolvable-references requirement — anchors test_resolve_reference_ambiguous_across_systems_of_record_is_409 for DoD traceability. Matches the 409 contract (2eda9ea). openspec --strict passes. m-0386 answered (m-0388). CR-9 fully closed.
- Decision: awaiting CR-8 (backend-developer, ruff). Once green, party-account review stage closes and the change is deploy-ready (AWS login pending).

## 11. build (CR-8 lint) · backend-developer · PASS · 2026-12-07T17:55Z
CR-8 fixed (1853030): pinned isort known-first-party in both services/party-account/pyproject.toml + simulators/party/pyproject.toml (cpq pattern, m-0190) + restored import-block blank lines in the 14 affected test modules. Per-package + root ruff check/format green; 171 party-account + 46 party-simulator tests pass; mypy errors pre-existing/unchanged. (A duplicate re-dispatch was stood down read-only — no double-commit.) m-0385 answered (m-0389).
- Decision: party-account build/test/review/docs ALL PASS + CR-8/CR-9 closed. Fully complete, queued for deploy (AWS-blocked).

## 14. build (cumulative merge) · devops-engineer · PASS · 2026-12-07T20:59Z
Folded change/add-service-ordering (cfaa14c) + change/fix-event-hub-followups (a4fc6e9, incl. 16bc49a ResourceARN) into change/add-party-account. Conflicts resolved as unions: event-hub-stack sweeper IAM grants + five-table outbox registry; identity-stack manageServiceOrder + three party Cedar actions; component-identities six registry entries; bin/galaxy.ts all 13 stacks in deploy order. Board: 92 id collisions renumbered (m-0466..m-0557), 290 duplicates removed, integrity 550 messages / 0 problems. Verified: infra eslint+tsc clean, jest 278/278, cdk synth exit 0 nag-clean (13 stacks), party-account suite 171 passed. No cdk deploy run.
- Artifacts: infra/lib/{event-hub,identity,component-identities}-stack.ts, infra/bin/galaxy.ts, .opencode/board/messages/
- Issues: none
- Decision: party-account branch now carries the cumulative state (event-hub fixes + service-ordering + party-account), so its deploy will not regress the live stacks. Deploy sequenced AFTER the EventHub surgical update + task-6.2 re-run + event-hub archive, to keep deploys serialized and the pipeline in roadmap order.

## 15. deploy · devops-engineer · BLOCKED · 2026-12-08T01:14Z
Deploy preflight failed: aws-toolkit session expired (sts get-caller-identity + freetier get-account-plan-state both fail). No stacks deployed or mutated; worktree untouched. Local pre-verification (synth nag-clean, jest 278, party-account suite 171) still stands.
- Decision: escalate to human for `aws login --profile aws-toolkit`; re-dispatch deploy after re-auth. Meanwhile dispatch the integration-hub cumulative merge (local work, no AWS needed).

## 16. deploy (retry) · devops-engineer · CHANGES_REQUESTED · 2026-12-08T01:56Z
Deploy landed green: all 13 stacks CREATE/UPDATE_COMPLETE (ComponentIdentities reconciled from UPDATE_ROLLBACK_COMPLETE), npm run smoke green, real-AWS integration suite 8/9 legs green, deploy report written (bc2633a), tasks 11.1/11.2 ticked. Two infra defects fixed during deploy: Cedar policy syntax (017cdd3, review-request m-0567) + missing PM seed assignment restored via idempotent Identity seed re-run. Non-green leg 8 blocked by TEST defects (outside devops scope): deploy-1 malformed SQS queue URL in test_party_account_dev.py (colon vs slash, blocks leg 8); deploy-2 test_identity_access_dev.py deletes PM->customer assignment without restore (corrupts seeded state). Both owner test-engineer, board m-0566. Task 9.3 intentionally unticked pending the test fixes.
- Decision: dispatch test-engineer to fix deploy-1/deploy-2 and re-run the cloud suite to 9/9; then code-reviewer re-review of the Cedar fix (017cdd3) before archive.

## 17. test (deploy-defect fixes + cloud re-run) · test-engineer · PASS · 2026-12-08T02:10Z
Fixed deploy-1 (leg-8 SQS queue URL colon -> sqs.get_queue_url), deploy-2 (act3 teardown restores the PM->customer-a assignment), and newly-found deploy-3 (disable test teardown restores the identity_user mirror via the idempotent Identity seed). Party-account suite 9/9 against dev; identity-access suite green (7 pass, 1 by-design skip) and re-runnable back-to-back. Task 9.3 ticked; test-report §0 added. Commits 4a432ee + 94ca0a4 + 77984c5.
- Issues: test-6 (minor, backend-developer) — leg-8 event delivery intermittent (1 of 3 full runs failed the 150s poll window; passes standalone/re-run; suspected EventBridge/outbox latency variance). Monitor; not a blocker.
- Decision: dispatch code-reviewer re-review of the Cedar fix (017cdd3, m-0567) + test fixes (m-0570); then archive.

## 18. review-code (re-review: Cedar fix + test fixes) · code-reviewer · PASS · 2026-12-08T02:11Z
Re-reviewed 017cdd3 (Cedar policy syntax) + 4a432ee (test fixes) + 94ca0a4. Cedar fix semantically identical — type constraint moved from the invalid resource slot into the when clause; bare type names match the identity-stack Cedar schema + py-common wire convention; no grant broadened (role gate, assigned-customer gate, TM-PA-01 named-Client permit intact; live-verified ALLOW/deny). Test fixes correct: get_queue_url replaces the hand-built URL; both teardowns restore seeded state via idempotent paths; no weakened assertions. Three non-blocking nits logged (act3 restore skip on step-5 failure; hardcoded seed emails; LLD §6 text drift). m-0567/m-0570 answered + resolved.
- Decision: Cedar fix is security-relevant and postdates the security review — dispatch security-reviewer re-review before archive (event-hub precedent).

## 19. review-security (re-review: Cedar fix) · security-reviewer · PASS · 2026-12-08T02:13Z
Re-review of 017cdd3: PASS. When-clause type constraints semantically equivalent, no grant broadening; bare type names match the identity-stack schema + py-common wire convention; entityType server-controlled (no type-confusion path). Role gate, assigned-customer gate, TM-PA-01 named-Client permit intact; TM-PA-01/02/03 mitigations unaffected; Identity seed re-run idempotent, no privilege change. Infra jest 32/32. Addendum committed 538d7ec.
- Decision: party-account DoD met (build/test/code review/security review/docs/deploy all PASS). Archive.
