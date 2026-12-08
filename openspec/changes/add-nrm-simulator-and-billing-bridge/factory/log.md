# Factory log: add-nrm-simulator-and-billing-bridge

## 1. scope + requirements · product-analyst · PASS · 2026-12-08T08:20Z
Scoped as a single change per roadmap #4. proposal.md + delta specs: billing-bridge (6 MODIFIED, 3 ADDED: registry-resolved billing system, TMF630 instruction state machine with PONR at dispatch, sync/async idempotent entry, fallout with bounded retries, TMF688 events) + simulators (4 ADDED: vendor-style NRM API, scripted scenarios, admin-protected control API, resettable charge history). 13 requirements / 44 scenarios; validate --strict passes; committed 13cc494.
- Artifacts: openspec/changes/add-nrm-simulator-and-billing-bridge/{proposal.md,specs/billing-bridge/spec.md,specs/simulators/spec.md}
- Issues: none
- Decision: FAST TRACK — dispatch the technical-designer for ONE combined HLD+LLD design pass; keep the key contracts (contract-first).
