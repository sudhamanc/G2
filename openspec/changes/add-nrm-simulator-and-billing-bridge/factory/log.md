# Factory log: add-nrm-simulator-and-billing-bridge

## 1. scope + requirements · product-analyst · PASS · 2026-12-08T08:20Z
Scoped as a single change per roadmap #4. proposal.md + delta specs: billing-bridge (6 MODIFIED, 3 ADDED: registry-resolved billing system, TMF630 instruction state machine with PONR at dispatch, sync/async idempotent entry, fallout with bounded retries, TMF688 events) + simulators (4 ADDED: vendor-style NRM API, scripted scenarios, admin-protected control API, resettable charge history). 13 requirements / 44 scenarios; validate --strict passes; committed 13cc494.
- Artifacts: openspec/changes/add-nrm-simulator-and-billing-bridge/{proposal.md,specs/billing-bridge/spec.md,specs/simulators/spec.md}
- Issues: none
- Decision: FAST TRACK — dispatch the technical-designer for ONE combined HLD+LLD design pass; keep the key contracts (contract-first).

## 2. design (fast-track combined HLD+LLD) · technical-designer · PASS · 2026-12-08T08:30Z
Combined fast-track design delivered: design.md with High-level design (D1-D13: registry-resolved billing system, PONR-at-dispatch state machine, dual-entry idempotency, fallout, events) + Detailed design (16 sections: DSQL data model, hub seam, handlers, sweeper, NRM simulator, CDK/IAM, error model, test hooks). 3 contract-first files (billing-bridge OpenAPI, NRM simulator OpenAPI, billing-bridge AsyncAPI), all Redocly-clean; openspec validate --strict passes. Commits d226493 + 1663305. Board threads answered/resolved; design decisions posted for challenge.
- Artifacts: openspec/changes/add-nrm-simulator-and-billing-bridge/design.md, contracts/openapi/billing-bridge.yaml, contracts/openapi/simulators/nrm.yaml, contracts/asyncapi/billing-bridge.yaml
- Issues: none
- Decision: FAST TRACK — dispatch the security-reviewer for the lean pre-build threat sketch (full threat model + security review come after build, before archive); then plan.

## 3. threat-model (fast-track lean sketch) · security-reviewer · PASS · 2026-12-08T08:30Z
Lean pre-build threat sketch written (11 threats + required mitigations; da8641f). Top pre-build concerns: (1) no double-charge — all three idempotency layers must hold, retries never use a new key; (2) PONR-at-dispatch enforced via guarded transitions only; (3) split-secret callback topology (TM-IS-01/04) — the simulator never holds the receiver secret. Full STRIDE + security review deferred to post-build. Red-flag m-0778: billingAccountId accepted unverified from the submitter payload — build must record it verbatim for audit; verify-vs-party-account decision deferred to the post-build threat model.
- Artifacts: openspec/changes/add-nrm-simulator-and-billing-bridge/factory/threat-model.md
- Issues: m-0778 (red-flag, build must record billingAccountId verbatim for audit)
- Decision: FAST TRACK — dispatch the delivery-planner for tasks.md (owner-tagged, verifiable); the build carries the threat-sketch mitigations + the m-0778 audit note.

## 4. plan · delivery-planner · PASS · 2026-12-08T08:34Z
tasks.md written — 32 owner-tagged verifiable tasks in 11 dependency-ordered groups; groups 7 (simulator) + 8 (infra) run parallel with groups 2-6 (service); deploy group marked deploy-stage, docs group deferred to post-build per the fast track. All threat-sketch mitigations + red-flag m-0778 (billingAccountId verbatim audit) carried; all 44 spec scenarios covered + traced by task 9.4. validate --strict passes; committed 7bfa712.
- Artifacts: openspec/changes/add-nrm-simulator-and-billing-bridge/tasks.md
- Issues: none
- Decision: FAST TRACK — dispatch the build (backend-developer for the service + simulator groups, devops-engineer for the infra group in mode build); test + docs + deploy are separate stages.
