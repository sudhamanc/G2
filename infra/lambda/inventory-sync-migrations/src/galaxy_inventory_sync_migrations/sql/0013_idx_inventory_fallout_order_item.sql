-- 0013 — async index: fallout reads by order / order item (design §2).
CREATE INDEX ASYNC inventory_fallout_order_item_idx
  ON inventory_fallout (order_id, order_item_id);
