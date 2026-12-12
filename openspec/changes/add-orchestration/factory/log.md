# Factory log: add-orchestration
## 1. scope · factory · PASS · 2026-12-12T04:06:20Z
Intake: skeleton roadmap item #6 add-orchestration selected by human (deps skeleton 2+5 done; critical path unlocking 8/8b/9 and the agent/UI tracks). Scope decision already made by docs/roadmap/order-walking-skeleton.md: single change, no initiative needed.
- Artifacts: none
- Issues: none
- Decision: Proceed to Stage 2 requirements (product-analyst, mode requirements).
## 2. requirements · product-analyst · PASS · 2026-12-12T04:08:46Z
Change created: proposal.md + specs/orchestration delta (7 MODIFIED baseline requirements made concrete, 6 ADDED: order-state rollup, amendment diffing, cancellation, TMF701/TMF630 retrieval, platform-convention events, authorization, no-code-new-products). 13 requirements, all with WHEN/THEN scenarios; §2.2 guardrails honored; scope = orchestration backend only.
- Artifacts: openspec/changes/add-orchestration/proposal.md,openspec/changes/add-orchestration/specs/orchestration/spec.md
- Issues: none
- Decision: Gate verified (openspec status proposal+specs done; validate --strict passes; no open board threads to product-analyst). Dispatch Stage 3 HLD to solution-architect.
## 3. hld · solution-architect · PASS · 2026-12-12T04:13:25Z
design.md ## High-level design (792 lines): 14 decisions D1-D14 (shared-expander plan building, event-driven coordinator, item start protocol, one durable execution per plan item with named-execution idempotency + single control/result callback, dual generation counters, jeopardy timers + sweeper, layered-retry fallout, PONR-aware amendment diffing, upstream-only reporting, plan tables as projections, TMF701 v4 exposure, seven events, milestone naming convention D13, Cedar authorization). 5 sequence diagrams, traceability table for all 13 spec requirements. New ADR-0020 (plan-item durable execution lifecycle).
- Artifacts: openspec/changes/add-orchestration/design.md,docs/adr/0020-plan-item-durable-execution-lifecycle.md
- Issues: none
- Decision: Gate verified (HLD section present, validate --strict passes, no open threads to architect). Arbitrated m-1103 (milestone convention): accepted D13 named-step convention, decision m-1104, thread closed. Dispatch Stage 4 LLD to technical-designer.
## 4. lld · technical-designer · PASS · 2026-12-12T04:21:19Z
## Detailed design written (answers all 8 pinned HLD questions): DDL for six orchestration_* tables + outbox (typed columns, ASYNC indexes, UUID PKs, text+CHECK enums, OCC), ADR-0020 durable-execution step machine (stable-tuple invoke idempotency, wait_for_callback + polling fallback, reverse-order sagas, 1-year rollover), coordinator transaction boundaries + ready-item rule, PONR-fact computation, hub registrations/queue layout, per-function IAM + Cedar seeds, TMF error model, test hooks. Contracts: contracts/openapi/orchestration.yaml (TMF701 v4 + Galaxy extensions + gated commands) and contracts/asyncapi/orchestration.yaml (7 events + 5 consumed channels), both Redocly-lint clean. Challenges m-0926/0927/0928 answered+fixed; decisions m-1117/1118/1119 posted.
- Artifacts: openspec/changes/add-orchestration/design.md,contracts/openapi/orchestration.yaml,contracts/asyncapi/orchestration.yaml
- Issues: none
- Decision: Gate verified (Detailed design section present, contracts exist, validate --strict passes, addressed threads answered by designer). Dispatch Stage 5 threat-model to security-reviewer.
## 5. threat-model · security-reviewer · CHANGES_REQUESTED · 2026-12-12T04:23:33Z
STRIDE threat model written (factory/threat-model.md). Design honors m-0919 producer-trust, hub-owned callback auth, Cedar command gating, principal-scoped idempotency, hub SSRF guard, effect-free DLQ replay. 6 findings: TM-ORCH-01 major (product-analyst) token-only reads expose cross-customer plans/jobs/fallout to any authenticated user incl. customer PMs — spec-level; TM-ORCH-02 major (technical-designer) PONR TOCTOU on control callbacks; TM-ORCH-03..06 minor (technical-designer) unpinned hub callback IAM grant, envelope source/type validation, report grants not named-Client-bound, secrets-redaction path unstated. Board m-1121..m-1126.
- Artifacts: openspec/changes/add-orchestration/factory/threat-model.md
- Issues: threat-model-1 (product-analyst), threat-model-2..6 (technical-designer)
- Decision: Dispatch TM-ORCH-01 fix to product-analyst (spec delta) and TM-ORCH-02..06 fix to technical-designer (design) in parallel — independent tracks. Then re-run threat model (cycle 1 of 2).
## 6. requirements · product-analyst · PASS · 2026-12-12T04:24:49Z
TM-ORCH-01 fixed (m-1121): spec delta re-gates orchestration reads behind a distinct read authorization the customerProjectManager role does not hold; 'Any authenticated caller can read' scenario replaced by 403/200 pair; proposal records decision + rejected alternatives (row-filtering not implementable — no customer row key on plans/items; recorded acceptance contradicts §8.6) and that Portal customer-scoped status comes from project-management projections. Validate --strict passes. Decision m-1129 posted to technical-designer: D14 must add the read action (e.g. viewOrchestrationData), granted to order-operations/admin/internal, NOT customerProjectManager, fail-closed.
- Artifacts: openspec/changes/add-orchestration/specs/orchestration/spec.md,openspec/changes/add-orchestration/proposal.md
- Issues: none
- Decision: Gate verified (validate --strict passes). m-1129 forwarded to the running technical-designer session so D14 read-gating lands in the same fix cycle. Waiting on designer TM-ORCH-02..06 report, then re-run threat model.
## 7. lld · technical-designer · PASS · 2026-12-12T04:27:41Z
TM-ORCH-02..06 fixed in design.md + ADR-0020 addendum + both contracts: control-callback re-validation against execution phase/PONR (rule table; invalid = no-op + audit), hub SendDurableExecutionCallback* grant pinned to plan-item ARN only, envelope source/type validation + trigger-only own events pinned in design and all 5 AsyncAPI consume ops, named-Client report grants (T14 precedent), assert_no_secrets before external_refs persist and callback/result logging. m-1129 folded in: D14 + Cedar seeds + OpenAPI contract gate reads with new viewOrchestrationData action (fail closed, not customerProjectManager). validate --strict passes; contracts lint clean; m-1122..m-1126 answered+fixed.
- Artifacts: openspec/changes/add-orchestration/design.md,contracts/openapi/orchestration.yaml,contracts/asyncapi/orchestration.yaml,docs/adr/0020-plan-item-durable-execution-lifecycle.md
- Issues: none
- Decision: Both fix tracks done (analyst entry 6, designer entry 7). Re-run threat model (cycle 1 of 2) with security-reviewer.
## 8. threat-model · security-reviewer · PASS · 2026-12-12T04:29:25Z
Threat model re-run (cycle 1): all six findings TM-ORCH-01..06 verified fixed against delivered artifacts (D14 viewOrchestrationData rewrite, control-callback validation rule table, ARN-only hub callback grant, envelope validation, named-Client report grants, redaction path; spec 403/200 scenarios; both contracts; ADR-0020 addendum). Threads m-1121..m-1126 verified+closed by raiser. New surface re-reviewed: no new blocker/major findings; one non-blocking observation OBS-1 (four read-op descriptions don't repeat the read-action wording; normative sources cover all reads). factory/threat-model.md final.
- Artifacts: openspec/changes/add-orchestration/factory/threat-model.md
- Issues: none
- Decision: Gate PASS. No --checkpoint plan requested: dispatch Stage 6 plan to delivery-planner.
## 9. plan · delivery-planner · PASS · 2026-12-12T04:31:58Z
tasks.md: 10 ordered groups, 33 owner-tagged tasks (backend 21, devops 4, test 5, tech-writer 3). All 14 spec-delta requirements (57 scenarios) + every threat-model remediation (TM-ORCH-01..06 + OBS-1) mapped to implementation and test tasks. Group 7 (infra) parallel with groups 2-6 after group 1; group 9 (docs) parallel post-build; groups 8/10 stage-gated. Sequencing decision m-1137.
- Artifacts: openspec/changes/add-orchestration/tasks.md
- Issues: none
- Decision: Gate verified (tasks done, validate --strict passes, every task owner-tagged). No plan checkpoint requested. Start Stage 7 build: group 1 first.
