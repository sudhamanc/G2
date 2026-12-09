-- 0010 — async index for the "readable from both items" filter (design §2;
-- the uq_product_order_item_rel index covers item_id as leading column).
CREATE INDEX ASYNC product_order_item_rel_related_item_idx
  ON product_order_item_relationship (related_item_id);
