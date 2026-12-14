# Factory log: refactor-shared-outbox-sweeper

## 1. requirements · product-analyst · PASS · 2026-12-14T07:43:03Z
Scoped by full-platform roadmap row 25. Change created: proposal.md with skip_specs:true (pure behavior-preserving refactor; schema-permitted N/A recorded in Capabilities). Scope correction D1: the recovery sweeper is already shared in event-hub and is NOT moved; the genuinely duplicated publish tail (publish_rows/publish_state_change/inline loops, mark_outbox_published, OUTBOX_TABLE wiring across 10 emitters) is extracted into galaxy_common; SQL hardening (9 repositories' f-string column lists + project-management order_by) via validating helper + CI guard. Strict validation green. Decision m-1483.
- Artifacts: openspec/changes/refactor-shared-outbox-sweeper/proposal.md
- Issues: none
- Decision: Gate PASS; dispatch HLD (solution-architect)
