-- 0012_idx_orchestration_plan_item_soi.sql — async index on the service-order-item ref
CREATE INDEX ASYNC orchestration_plan_item_soi_idx
ON orchestration_plan_item (service_order_item_id);
