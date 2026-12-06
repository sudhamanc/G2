-- 0012 — async index for the active-cancellation check (design §2).
CREATE INDEX ASYNC product_order_cancellation_order_idx
  ON product_order_cancellation (order_id);
