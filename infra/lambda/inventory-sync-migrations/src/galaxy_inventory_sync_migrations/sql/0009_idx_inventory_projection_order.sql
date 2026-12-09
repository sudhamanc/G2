-- 0009 — async index: the projection's orderId filter (design §2).
CREATE INDEX ASYNC inventory_projection_order_idx
  ON inventory_projection (order_id);
