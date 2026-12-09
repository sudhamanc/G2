-- 0013 — the fallout collection's order/order-item filters (design §2).
CREATE INDEX ASYNC billing_fallout_order_item_idx
  ON billing_fallout (order_id, order_item_id);
