# Factory log: add-project-management-core

## 1. scope + requirements · product-analyst · PASS · 2026-12-08T08:21Z
Scoped as one change (roadmap #6). proposal.md + specs/project-management/spec.md deltas (3 ADDED, 4 MODIFIED, 1 REMOVED with migration — appointments deferred to #7; 8 requirements / 20 scenarios). Covers event-fed project/site/milestone creation from TMF622 orders, TMF630 customerProject API with idempotency + TMF errors, milestone jeopardy roll-up, RAID/tasks, assigned-customer scoping, five galaxy.project-management events. Appointments (TMF646) + exportable status reports deferred to roadmap #7. validate --strict passes; committed b9ec84a.
- Artifacts: openspec/changes/add-project-management-core/{proposal.md,specs/project-management/spec.md}
- Issues: none (note: 1 REMOVED requirement with migration — the spec sync at archive handles it)
- Decision: FAST TRACK — dispatch the technical-designer for ONE combined HLD+LLD design pass; keep the key contracts (contract-first).
