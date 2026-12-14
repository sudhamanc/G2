# Factory log: add-notification-service

## 1. requirements · product-analyst · PASS · 2026-12-14T07:21:30Z
Scoped by consolidation roadmap row 17 (new notifications capability). Change created: proposal.md + specs/notifications/spec.md (9 ADDED reqs / 24 scenarios: hub-event consumption with dedup and ≤30s bound, rules-as-data, deadline sweep, six OM-PM-81 seed categories with at-risk disabled pending four-date model, recipient-scoped in-app + email with bounded retries, announcement events, scoped agent tool). Strict validation green. Decision m-1457.
- Artifacts: openspec/changes/add-notification-service/proposal.md,openspec/changes/add-notification-service/specs/notifications/spec.md
- Issues: none
- Decision: Gate PASS; dispatch HLD (solution-architect)
## 2. hld · solution-architect · PASS · 2026-12-14T09:22:47Z
HLD PASS: new notifications component — pure hub-event consumer (SQS+DLQ, two-layer event-id dedup), rules-as-data in DSQL behind a TMF630 API, checkpointed deadline sweep (once-per-item-per-due-date), SES/capture email transport with bounded retries + audited resend, hub announcements + best-effort AppSync live updates, scoped read-only MCP tool. ADRs 0026-0028 (numbers collide with the parallel wave; renumber at cleanup). validate --strict green; m-1457 adopted, decision m-1495.
- Artifacts: openspec/changes/add-notification-service/design.md
- Issues: none
- Decision: Gate PASS; dispatch LLD (technical-designer) next. ADR renumber deferred to wave cleanup.
