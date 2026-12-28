-- 0027_orchestration_manual_task_open_uk.sql — genuinely partial unique index:
-- at most one OPEN task per plan item (add-capability-registry, design ›
-- Detailed design §3.3; ADR-0036 — mirrors orchestration_fallout_task_open_uk).
-- Completed/cancelled rows remain history so a fallout retry can open a
-- fresh task; the predicate is the typed ``state`` column, never jsonb.
CREATE UNIQUE INDEX ASYNC orchestration_manual_task_open_uk
ON orchestration_manual_task (plan_item_id) WHERE state = 'open';
