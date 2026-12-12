-- 0015_idx_orchestration_fallout_task_order.sql — async index on the fallout queue order filter
CREATE INDEX ASYNC orchestration_fallout_task_order_idx
ON orchestration_fallout_task (product_order_id);
