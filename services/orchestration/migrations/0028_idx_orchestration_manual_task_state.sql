-- 0028_idx_orchestration_manual_task_state.sql — async index for the
-- ``GET /manualTask?state=`` filter (add-capability-registry, design ›
-- Detailed design §3.3).
CREATE INDEX ASYNC orchestration_manual_task_state_idx
ON orchestration_manual_task (state);
