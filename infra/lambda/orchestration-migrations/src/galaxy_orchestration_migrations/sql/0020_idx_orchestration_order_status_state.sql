-- 0020_idx_orchestration_order_status_state.sql — async index on the order-status state filter
CREATE INDEX ASYNC orchestration_order_status_state_idx
ON orchestration_order_status (state);
