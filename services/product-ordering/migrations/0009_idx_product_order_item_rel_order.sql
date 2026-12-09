-- 0009 — async index for the item-relationship list operation (design §2).
CREATE INDEX ASYNC product_order_item_rel_order_idx
  ON product_order_item_relationship (order_id);
