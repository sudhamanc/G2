-- 0007 — async index on the product-order link (design §2; the
-- ``productOrderId`` collection filter + the cancellation/revision
-- propagation load read it). CREATE INDEX ASYNC per DSQL rule 6.
CREATE INDEX ASYNC service_order_product_order_idx ON service_order (product_order_id);
