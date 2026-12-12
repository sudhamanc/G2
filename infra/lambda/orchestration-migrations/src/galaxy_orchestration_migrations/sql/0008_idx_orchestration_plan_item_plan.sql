-- 0008_idx_orchestration_plan_item_plan.sql — async index on the item load by plan (the ready-item load)
CREATE INDEX ASYNC orchestration_plan_item_plan_idx
ON orchestration_plan_item (plan_id);
