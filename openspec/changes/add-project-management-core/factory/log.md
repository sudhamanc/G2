# Factory log: add-project-management-core

## 1. scope + requirements · product-analyst · PASS · 2026-12-08T08:21Z
Scoped as one change (roadmap #6). proposal.md + specs/project-management/spec.md deltas (3 ADDED, 4 MODIFIED, 1 REMOVED with migration — appointments deferred to #7; 8 requirements / 20 scenarios). Covers event-fed project/site/milestone creation from TMF622 orders, TMF630 customerProject API with idempotency + TMF errors, milestone jeopardy roll-up, RAID/tasks, assigned-customer scoping, five galaxy.project-management events. Appointments (TMF646) + exportable status reports deferred to roadmap #7. validate --strict passes; committed b9ec84a.
- Artifacts: openspec/changes/add-project-management-core/{proposal.md,specs/project-management/spec.md}
- Issues: none (note: 1 REMOVED requirement with migration — the spec sync at archive handles it)
- Decision: FAST TRACK — dispatch the technical-designer for ONE combined HLD+LLD design pass; keep the key contracts (contract-first).

## 2. design (fast-track combined HLD+LLD) · technical-designer · PASS · 2026-12-08T08:56Z
Combined fast-track design + 2 contracts landed (d8b2da0). design.md: High-level + Detailed (11 decisions D1-D11; 9-table DSQL model + outbox; event-fed consumer projection; Cedar PM scoping; error model; test hooks). Contracts: contracts/openapi/project-management.yaml (TMF630 customerProject + projectSite/milestone read-only + raItem/projectTask, 16 operations) + contracts/asyncapi/project-management.yaml (the five galaxy.project-management events + consumed product-ordering channels + orchestration jeopardy forward-seam) — both Redocly-valid. openspec validate --strict passes. Forward seam flagged: the milestone-jeopardy trigger is an event owned by orchestration (skeleton #6, undelivered) — the roll-up logic is delivered + unit-tested, tests seed the signal directly. The #7 boundary (appointments TMF646 + exportable reports) is noted.
- Artifacts: openspec/changes/add-project-management-core/design.md, contracts/openapi/project-management.yaml, contracts/asyncapi/project-management.yaml
- Issues: none (forward seam noted)
- Decision: FAST TRACK — dispatch the security-reviewer for the lean pre-build threat sketch (Cedar PM scoping, event-fed projection, the customerProject API); then plan.
