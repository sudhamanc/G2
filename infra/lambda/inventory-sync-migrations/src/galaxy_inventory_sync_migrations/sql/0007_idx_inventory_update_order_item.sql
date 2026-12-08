-- 0007 — async index: order-item reads (design §2).
CREATE INDEX ASYNC inventory_update_order_item_idx
  ON inventory_update (order_id, order_item_id);
