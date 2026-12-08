-- 0009 — the billing-state collection's orderId filter (design §2).
CREATE INDEX ASYNC billing_state_order_idx ON billing_state (order_id);
