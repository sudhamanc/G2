-- 0035 — the orchestration_plan_item.product_order_item_id index
-- (add-four-date-model, design › orchestration DDL): serves the date-refresh
-- and reconciliation mapping from a product order item to its plan items on a
-- typed column. One DDL statement per file.
CREATE INDEX ASYNC orchestration_plan_item_product_order_item_idx
ON orchestration_plan_item (product_order_item_id);
