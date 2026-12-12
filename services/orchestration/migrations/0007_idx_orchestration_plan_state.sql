-- 0007_idx_orchestration_plan_state.sql — async index on the plan collection's state filter
CREATE INDEX ASYNC orchestration_plan_state_idx
ON orchestration_plan (state);
