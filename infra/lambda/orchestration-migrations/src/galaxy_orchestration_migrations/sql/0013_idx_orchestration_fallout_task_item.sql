-- 0013_idx_orchestration_fallout_task_item.sql — async index on the fallout task item ref
CREATE INDEX ASYNC orchestration_fallout_task_item_idx
ON orchestration_fallout_task (item_id);
