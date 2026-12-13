-- 0010_idx_orchestration_plan_item_plan_state.sql — async composite index on the plan+state filter
CREATE INDEX ASYNC orchestration_plan_item_plan_state_idx
ON orchestration_plan_item (plan_id, state);
