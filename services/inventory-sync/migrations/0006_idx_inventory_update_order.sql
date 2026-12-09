-- 0006 — async index: the collection's orderId filter (design §2).
CREATE INDEX ASYNC inventory_update_order_idx
  ON inventory_update (order_id);
