-- 0019_idx_orchestration_order_status_so.sql — async index on the order-status service-order filter
CREATE INDEX ASYNC orchestration_order_status_so_idx
ON orchestration_order_status (service_order_id);
