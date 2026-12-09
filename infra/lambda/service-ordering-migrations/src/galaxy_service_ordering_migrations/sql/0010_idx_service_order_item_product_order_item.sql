-- 0010 — async index on the revision-diff match key (design §2; the
-- revision path loads the current items by source product order item).
-- CREATE INDEX ASYNC per DSQL rule 6.
CREATE INDEX ASYNC service_order_item_product_order_item_idx
  ON service_order_item (product_order_item_id);
