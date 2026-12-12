-- 0009_idx_orchestration_plan_item_service_order.sql — async index on the item service-order filter
CREATE INDEX ASYNC orchestration_plan_item_service_order_idx
ON orchestration_plan_item (service_order_id);
