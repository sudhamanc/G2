-- 0006_idx_orchestration_plan_product_order.sql — async index on the plan collection's product-order filter
CREATE INDEX ASYNC orchestration_plan_product_order_idx
ON orchestration_plan (product_order_id);
