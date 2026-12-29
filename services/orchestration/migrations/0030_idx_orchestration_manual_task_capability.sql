-- 0030_idx_orchestration_manual_task_capability.sql — async index for the
-- ``GET /manualTask?capability=`` filter (add-capability-registry, design ›
-- Detailed design §3.3).
CREATE INDEX ASYNC orchestration_manual_task_capability_idx
ON orchestration_manual_task (capability, created_at);
