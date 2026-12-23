-- 0023_idx_orchestration_audit_record_order.sql — the order-filtered history
-- index (design › Data model / Q7): orchestration is the ONE component whose
-- spec'd queries filter by order — ``(order_id, recorded_at)`` backs the
-- ``orderId`` filter (all plans and plan items of one order, newest first).
-- product-ordering needs no such index (its specs query by entity only).
CREATE INDEX ASYNC orchestration_audit_record_order_idx
ON orchestration_audit_record (order_id, recorded_at);