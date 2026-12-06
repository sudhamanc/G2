-- 0008 — async index for the child load on read (design §2).
CREATE INDEX ASYNC product_order_item_order_idx ON product_order_item (order_id);
