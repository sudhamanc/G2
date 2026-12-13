-- 0014_idx_orchestration_fallout_task_state.sql — async index on the fallout queue state filter
CREATE INDEX ASYNC orchestration_fallout_task_state_idx
ON orchestration_fallout_task (state);
