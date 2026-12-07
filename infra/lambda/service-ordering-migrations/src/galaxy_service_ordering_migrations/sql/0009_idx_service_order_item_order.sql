-- 0009 — async index on the service-order child load (design §2; the read
-- by id loads the items). CREATE INDEX ASYNC per DSQL rule 6.
CREATE INDEX ASYNC service_order_item_order_idx ON service_order_item (service_order_id);
