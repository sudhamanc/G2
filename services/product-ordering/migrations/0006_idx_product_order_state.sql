-- 0006 — async index on the order state filter (design §2; the collection's
-- ``state`` filter reads it). CREATE INDEX ASYNC per DSQL rule 6.
CREATE INDEX ASYNC product_order_state_idx ON product_order (state);
