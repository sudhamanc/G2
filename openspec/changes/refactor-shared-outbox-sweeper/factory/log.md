# Factory log: refactor-shared-outbox-sweeper

## 1. requirements · product-analyst · PASS · 2026-12-14T07:43:03Z
Scoped by full-platform roadmap row 25. Change created: proposal.md with skip_specs:true (pure behavior-preserving refactor; schema-permitted N/A recorded in Capabilities). Scope correction D1: the recovery sweeper is already shared in event-hub and is NOT moved; the genuinely duplicated publish tail (publish_rows/publish_state_change/inline loops, mark_outbox_published, OUTBOX_TABLE wiring across 10 emitters) is extracted into galaxy_common; SQL hardening (9 repositories' f-string column lists + project-management order_by) via validating helper + CI guard. Strict validation green. Decision m-1483.
- Artifacts: openspec/changes/refactor-shared-outbox-sweeper/proposal.md
- Issues: none
- Decision: Gate PASS; dispatch HLD (solution-architect)
## 2. hld · solution-architect · PASS · 2026-12-14T10:44:51Z
HLD PASS (skip_specs behavior-preserving refactor): new galaxy_common/outbox.py OutboxBinding(table, publisher-factory, provider_default) → write()/publish() + shared conditional mark with canonical per-row-absorb error semantics (never raises; no added idempotency layer); convergence deltas (orchestration gains missing PublishFailures metric — closes a hub-alarm blind spot; service-catalog None-publisher skip + model-registry env table unified; product-catalog single-row delegates); phased migration A(py-common core)→B(ten service groups, canonical first/deviants last, one service per commit group with green suite)→C(nine repository SQL groups)→D(AST guard); SQL hardening = validated composition helper in galaxy_common.db (fail-closed identifier regex, column_list/order_by_clause/select_from) + pytest AST guard; signature-identical shims keep ~25 call sites + tests untouched (only edit: relocate ~11 duplicated conditional-mark tests verbatim to py-common). ADRs 0032/0033. validate green; m-1483 adopted (m-1548), decision m-1549.
- Artifacts: openspec/changes/refactor-shared-outbox-sweeper/design.md
- Issues: ADR 0032/0033 commit deferred to cleanup pass
- Decision: Gate PASS; dispatch LLD (technical-designer). This is a refactor — LLD gate is ## Detailed design + PASS, no contract deltas (skip_specs).
